"""Password reset / recovery emails say how long their code or link lasts (bug report #4).

── THE BUG ─────────────────────────────────────────────────────────────────────────────
The password-reset code email (IDN-007 "Additional verification") and the recovery-address
confirmation email stated their deadline only as a UTC timestamp ("Expires at 09 Dec 2026,
06:45 UTC"), which a reader in IST has to convert to know how long they have. The report's
expected result: state the duration ("expires in 15 minutes"), or localize the time.

The server has no record of the reader's zone, so both emails now state the DURATION, in
the body and as an "Expires in" row, and keep the exact UTC deadline beside it (security
mail is audit-sensitive). That deadline is now the stored challenge's own `expires_at` —
the router used to compute a second now()+TTL for the email.

Nothing about validity changed: the code still lives RECOVERY_TTL_MINUTES (15) and the
link RECOVERY_CONTACT_TTL_MINUTES (60), and expired / wrong codes are still refused.

The flow tests use the same harness as test_identity_lifecycle.py: the Resend call is
intercepted at `httpx.post`, so no network request is ever made.
"""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

import app.email as email_mod
import app.main as m
from app import ratelimit
from app.crud import recovery as recovery_crud
from app.db import SessionLocal
from app.models import (
    ACCOUNT_RECOVERY,
    RECOVERY_CONTACT,
    AccountRecovery,
    AccountStateEvent,
    ElevationSession,
    IdentityChallenge,
    Organization,
    SignInEvent,
    StepUpGrant,
    User,
)
from app.routers.auth import _utc_stamp
from app.security import hash_password, verify_password

UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
PASSWORD = "correct-horse-battery"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120 Safari/537.36"
VERIFY_SUBJECT = email_mod.IDN_007_SUBJECT_VERIFICATION
CONTACT_SUBJECT = "Confirm your Zoiko Stream recovery address"


# ── harness ─────────────────────────────────────────────────────────────────────────────

class _Resp:
    status_code = 200
    text = "{}"

    def raise_for_status(self):
        return None


class Captured:
    def __init__(self):
        self.calls = []

    def __call__(self, url, headers=None, json=None, timeout=None):
        self.calls.append(json or {})
        return _Resp()

    def of(self, subject):
        hits = [c for c in self.calls if c.get("subject") == subject]
        assert hits, f"no message with subject {subject!r}; got {[c.get('subject') for c in self.calls]}"
        return hits[-1]


def _capture():
    cap = Captured()
    return cap, patch.object(email_mod.httpx, "post", cap)


def _row(text, label):
    """The value of a `Label: value` row in a plain-text security email."""
    for line in text.splitlines():
        if line.startswith(f"{label}: "):
            return line.split(": ", 1)[1]
    raise AssertionError(f"no {label!r} row in:\n{text}")


def _new_email(tag="rexp"):
    return f"{tag}-{uuid.uuid4().hex[:12]}@example.com"


def _make_user(email):
    db = SessionLocal()
    try:
        org = Organization(name=f"REXP Org {uuid.uuid4().hex[:6]}", status="active")
        db.add(org)
        db.flush()
        db.add(User(
            org_id=org.id, full_name="Jane Doe", role="org_admin", is_active=True,
            email=email.lower(), username=f"u{uuid.uuid4().hex[:10]}",
            password_hash=hash_password(PASSWORD), email_verified=True,
            email_verified_at=datetime.now(UTC)))
        db.commit()
    finally:
        db.close()


def _cleanup(email):
    db = SessionLocal()
    try:
        db.query(AccountStateEvent).filter(AccountStateEvent.email == email.lower()).delete()
        user = db.query(User).filter(User.email == email.lower()).one_or_none()
        if user is None:
            db.commit()
            return
        for model in (SignInEvent, IdentityChallenge, AccountRecovery, ElevationSession,
                      StepUpGrant):
            db.query(model).filter(model.user_id == user.id).delete()
        org_id = user.org_id
        db.delete(user)
        db.commit()
        org = db.get(Organization, org_id)
        if org is not None and not db.query(User).filter(User.org_id == org_id).count():
            db.delete(org)
            db.commit()
    finally:
        db.close()


def _challenge(email, purpose):
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email.lower()).one()
        return db.query(IdentityChallenge).filter(
            IdentityChallenge.user_id == user.id, IdentityChallenge.purpose == purpose,
            IdentityChallenge.consumed_at.is_(None), IdentityChallenge.superseded_at.is_(None),
        ).one()
    finally:
        db.close()


def _forgot(client, email):
    ratelimit._HITS.clear()
    cap, ctx = _capture()
    with ctx:
        resp = client.post("/api/auth/forgot-password", json={"email": email})
    assert resp.status_code == 200, resp.text
    payload = cap.of(VERIFY_SUBJECT)
    return _row(payload["text"], "Verification code"), payload, resp.json()


@pytest.fixture
def user_email():
    email = _new_email()
    _make_user(email)
    yield email
    _cleanup(email)


# ── the template ────────────────────────────────────────────────────────────────────────

def test_expiry_minutes_label():
    assert email_mod.expiry_minutes_label(15) == "15 minutes"
    assert email_mod.expiry_minutes_label(60) == "60 minutes"
    assert email_mod.expiry_minutes_label(1) == "1 minute"


def test_the_reset_code_email_states_its_lifetime_in_html_and_text():
    cap, ctx = _capture()
    with ctx:
        email_mod.send_recovery_verification_email(
            "jane@example.com", code="042917", expires_at="09 Dec 2026, 06:45 UTC",
            expires_in_minutes=15)
    payload = cap.of(VERIFY_SUBJECT)
    text, body_html = payload["text"], payload["html"]

    assert "This code expires in 15 minutes." in text
    assert _row(text, "Expires in") == "15 minutes"
    # The exact deadline is still there, and still says which zone it is in.
    assert _row(text, "Expires at") == "09 Dec 2026, 06:45 UTC"
    assert _row(text, "Verification code") == "042917"

    assert "This code expires in 15 minutes." in body_html
    assert ">Expires in<" in body_html and ">15 minutes<" in body_html
    assert ">09 Dec 2026, 06:45 UTC<" in body_html
    # The existing wording and safety lines are untouched.
    for part in (text, body_html):
        assert "We will never ask for identity documents by email." in part
        assert email_mod.CODE_NEVER_READ_ALOUD in part


def test_the_recovery_link_email_states_its_lifetime_in_html_and_text():
    cap, ctx = _capture()
    with ctx:
        email_mod.send_recovery_contact_verification_email(
            "backup@example.com", confirm_url="https://app.example.com/recovery?token=abc",
            expires_at="09 Dec 2026, 07:30 UTC", expires_in_minutes=60)
    payload = cap.of(CONTACT_SUBJECT)
    text, body_html = payload["text"], payload["html"]
    assert "This link expires in 60 minutes." in text
    assert _row(text, "Expires in") == "60 minutes"
    assert _row(text, "Expires at") == "09 Dec 2026, 07:30 UTC"
    assert "This link expires in 60 minutes." in body_html
    assert "https://app.example.com/recovery?token=abc" in text


# ── timezone and date boundaries of the stated deadline ─────────────────────────────────

def test_a_deadline_after_midnight_utc_rolls_the_date_and_the_year():
    """Minted at 23:50 UTC on 31 Dec: the 15-minute code expires on 1 Jan of the NEXT year."""
    minted = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
    expires = minted + timedelta(minutes=recovery_crud.RECOVERY_TTL_MINUTES)
    assert _utc_stamp(expires) == "01 Jan 2027, 00:05 UTC"


def test_a_deadline_held_in_another_zone_is_still_stated_in_utc():
    """The same instant, held as IST (05:35 on 1 Jan), reads identically: always labelled,
    never shifted by the zone the datetime happens to carry."""
    assert _utc_stamp(datetime(2027, 1, 1, 5, 35, tzinfo=IST)) == "01 Jan 2027, 00:05 UTC"


# ── the real flow: what the email says IS what the server enforces ──────────────────────

def test_the_reset_email_states_the_codes_real_expiry_and_lifetime(user_email):
    client = TestClient(m.app)
    before = datetime.now(UTC)
    code, payload, body = _forgot(client, user_email)
    after = datetime.now(UTC)

    ch = _challenge(user_email, ACCOUNT_RECOVERY)
    # Validity is unchanged: still 15 minutes from the moment it was minted.
    assert before + timedelta(minutes=15) <= ch.expires_at <= after + timedelta(minutes=15)
    assert body["expires_in_minutes"] == recovery_crud.RECOVERY_TTL_MINUTES == 15

    text = payload["text"]
    assert _row(text, "Expires in") == "15 minutes"
    assert "This code expires in 15 minutes." in text
    # The stated deadline is the stored challenge's own, to the minute it is rendered at.
    assert _row(text, "Expires at") == _utc_stamp(ch.expires_at)
    assert code and len(code) == 6


def test_a_resent_code_states_the_new_codes_expiry(user_email):
    client = TestClient(m.app)
    _forgot(client, user_email)
    _code, payload, _ = _forgot(client, user_email)
    ch = _challenge(user_email, ACCOUNT_RECOVERY)          # the one live (unsuperseded) code
    assert _row(payload["text"], "Expires at") == _utc_stamp(ch.expires_at)


def test_expired_and_invalid_codes_are_still_rejected(user_email):
    client = TestClient(m.app)
    code, _payload, _ = _forgot(client, user_email)

    ratelimit._HITS.clear()
    ok = client.post("/api/auth/verify-otp", json={"email": user_email, "otp": code})
    assert ok.status_code == 200, "a live code is accepted before its deadline"

    ratelimit._HITS.clear()
    wrong = "000000" if code != "000000" else "111111"
    bad = client.post("/api/auth/verify-otp", json={"email": user_email, "otp": wrong})
    assert bad.status_code == 400, "a wrong code is refused"

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == user_email.lower()).one()
        ch = db.query(IdentityChallenge).filter(
            IdentityChallenge.user_id == user.id, IdentityChallenge.purpose == ACCOUNT_RECOVERY,
            IdentityChallenge.superseded_at.is_(None)).one()
        ch.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    finally:
        db.close()

    ratelimit._HITS.clear()
    assert client.post("/api/auth/verify-otp",
                       json={"email": user_email, "otp": code}).status_code == 400
    ratelimit._HITS.clear()
    cap, ctx = _capture()
    with ctx:
        reset = client.post("/api/auth/reset-password",
                            json={"email": user_email, "otp": code, "password": "brand-new-secret-1"})
    assert reset.status_code == 400, "an expired code cannot reset the password"
    assert cap.calls == [], "a refused reset sends nothing"

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == user_email.lower()).one()
        assert verify_password(PASSWORD, user.password_hash), "the password is unchanged"
    finally:
        db.close()


def test_the_recovery_link_email_states_the_links_real_expiry_and_lifetime(user_email):
    client = TestClient(m.app)
    ratelimit._HITS.clear()
    cap, ctx = _capture()
    with ctx:
        login = client.post("/api/auth/login", json={"identifier": user_email, "password": PASSWORD},
                            headers={"User-Agent": UA})
    assert login.status_code == 200, login.text
    auth = {"Authorization": f"Bearer {login.json()['access_token']}"}

    ratelimit._HITS.clear()
    cap, ctx = _capture()
    before = datetime.now(UTC)
    with ctx:
        r = client.post("/api/auth/recovery-contact",
                        json={"recovery_email": _new_email("rexp-backup")}, headers=auth)
    after = datetime.now(UTC)
    assert r.status_code == 200, r.text

    ch = _challenge(user_email, RECOVERY_CONTACT)
    assert before + timedelta(minutes=60) <= ch.expires_at <= after + timedelta(minutes=60)
    text = cap.of(CONTACT_SUBJECT)["text"]
    assert _row(text, "Expires in") == "60 minutes"
    assert "This link expires in 60 minutes." in text
    assert _row(text, "Expires at") == _utc_stamp(ch.expires_at)
