"""Event emails show the schedule in the EVENT's timezone, labelled (bug report #10).

── THE BUG ─────────────────────────────────────────────────────────────────────────────
An event created with "IST (India)" selected, 11:00-15:00, is stored correctly: the instant
is 05:30 UTC. Two automated emails then printed that instant with a bare
`start.strftime("%d %b %Y, %I:%M %p")`, i.e. its UTC wall-clock time with no zone at all:

  * EVT-001 "Event created" confirmation   (email._event_created_html), and
  * the "You're hosting this event" confirmation (email._self_host_html),

so the organizer read "30 Dec 2026, 05:30 AM" for an 11:00 AM IST event.

── THE FIX ─────────────────────────────────────────────────────────────────────────────
Both now render the start through the helper every newer event email already uses,
services/event_comms.event_timestamp (the event's own zone, always named), and add an
"Event timezone" row from event_comms.event_zone_label, e.g. "Asia/Kolkata (IST, UTC+05:30)".
The abbreviation and offset are read from the timezone database AT the event's start, so
nothing is hardcoded and a DST zone reads EST in January and EDT in July. An event with no
timezone follows event_comms.event_zone's documented fallback: the organization's zone,
then UTC, always labelled.

Delivery is unchanged: same recipients, same subjects, same trigger, same stored instant.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app import email as email_mod
from app.services import event_comms

UTC = timezone.utc


def ev(tz=None):
    return SimpleNamespace(timezone=tz)


def org(tz=None):
    return SimpleNamespace(timezone=tz, name="Acme")


def rendered(event, start, organization=None):
    """What the two emails are handed: the start line and the zone line."""
    return (event_comms.event_timestamp(event, start, organization) if start else None,
            event_comms.event_zone_label(event, start, organization))


def created_html(event, start, organization=None, status="scheduled"):
    starts, zone = rendered(event, start, organization)
    return email_mod._event_created_html("Asha", "Launch", starts, zone, status)


def self_host_html(event, start, organization=None):
    starts, zone = rendered(event, start, organization)
    return email_mod._self_host_html("Asha", "Launch", "Acme", starts, zone,
                                     "https://app.test/host")


# 30 Dec 2026, 11:00-15:00 IST, exactly as the report created it.
IST_START = datetime(2026, 12, 30, 5, 30, tzinfo=UTC)


# ── the reported case: IST ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("build", [created_html, self_host_html])
def test_an_ist_event_reads_11_00_am_ist_not_05_30(build):
    body = build(ev("Asia/Kolkata"), IST_START)
    assert "30 Dec 2026, 11:00 AM Asia/Kolkata" in body
    assert "Asia/Kolkata (IST, UTC+05:30)" in body
    assert "05:30 AM" not in body, "the UTC wall-clock time must not be shown unlabelled"


def test_the_shown_local_time_is_the_stored_instant():
    starts, _ = rendered(ev("Asia/Kolkata"), IST_START)
    shown = datetime.strptime(starts.rsplit(" ", 1)[0], "%d %b %Y, %I:%M %p")
    assert shown.replace(tzinfo=ZoneInfo("Asia/Kolkata")) == IST_START


# ── other zones, DST and date boundaries ────────────────────────────────────────────────

@pytest.mark.parametrize("zone, start, line, label", [
    # A non-IST zone, and the same zone either side of DST: the label follows the date.
    ("America/New_York", datetime(2027, 1, 15, 15, 0, tzinfo=UTC),
     "15 Jan 2027, 10:00 AM America/New_York", "America/New_York (EST, UTC-05:00)"),
    ("America/New_York", datetime(2027, 7, 15, 14, 0, tzinfo=UTC),
     "15 Jul 2027, 10:00 AM America/New_York", "America/New_York (EDT, UTC-04:00)"),
    ("Europe/London", datetime(2027, 1, 10, 12, 0, tzinfo=UTC),
     "10 Jan 2027, 12:00 PM Europe/London", "Europe/London (GMT, UTC+00:00)"),
    ("Europe/London", datetime(2027, 7, 10, 12, 0, tzinfo=UTC),
     "10 Jul 2027, 01:00 PM Europe/London", "Europe/London (BST, UTC+01:00)"),
    # DST change day itself (US: 14 Mar 2027, 02:00 -> 03:00).
    ("America/New_York", datetime(2027, 3, 14, 6, 30, tzinfo=UTC),
     "14 Mar 2027, 01:30 AM America/New_York", "America/New_York (EST, UTC-05:00)"),
    ("America/New_York", datetime(2027, 3, 14, 7, 30, tzinfo=UTC),
     "14 Mar 2027, 03:30 AM America/New_York", "America/New_York (EDT, UTC-04:00)"),
    # Southern hemisphere: daylight time in December.
    ("Australia/Sydney", datetime(2026, 12, 30, 0, 0, tzinfo=UTC),
     "30 Dec 2026, 11:00 AM Australia/Sydney", "Australia/Sydney (AEDT, UTC+11:00)"),
    # Date boundaries: the local DATE differs from the UTC date, in both directions.
    ("Asia/Kolkata", datetime(2026, 12, 30, 20, 0, tzinfo=UTC),
     "31 Dec 2026, 01:30 AM Asia/Kolkata", "Asia/Kolkata (IST, UTC+05:30)"),
    ("America/Los_Angeles", datetime(2027, 1, 1, 3, 0, tzinfo=UTC),
     "31 Dec 2026, 07:00 PM America/Los_Angeles", "America/Los_Angeles (PST, UTC-08:00)"),
    # A zone whose database entry has no letter abbreviation shows its offset only.
    ("Asia/Dubai", datetime(2026, 12, 30, 7, 0, tzinfo=UTC),
     "30 Dec 2026, 11:00 AM Asia/Dubai", "Asia/Dubai (UTC+04:00)"),
])
@pytest.mark.parametrize("build", [created_html, self_host_html])
def test_every_zone_is_rendered_in_its_own_local_time_and_named(build, zone, start, line, label):
    body = build(ev(zone), start)
    assert line in body
    assert label in body


def test_a_naive_stored_start_is_read_as_utc_as_everywhere_else():
    body = created_html(ev("Asia/Kolkata"), IST_START.replace(tzinfo=None))
    assert "30 Dec 2026, 11:00 AM Asia/Kolkata" in body


# ── missing timezone: the documented fallback ───────────────────────────────────────────

def test_no_event_timezone_falls_back_to_the_organizations_zone_labelled():
    body = created_html(ev(None), datetime(2027, 1, 15, 15, 0, tzinfo=UTC), org("Europe/Berlin"))
    assert "15 Jan 2027, 04:00 PM Europe/Berlin" in body
    assert "Europe/Berlin (CET, UTC+01:00)" in body


def test_no_timezone_anywhere_falls_back_to_utc_labelled_utc():
    body = created_html(ev(None), IST_START, org(None))
    assert "30 Dec 2026, 05:30 AM UTC" in body
    assert ">UTC<" in body


def test_an_unusable_event_timezone_falls_back_rather_than_mislabelling():
    body = created_html(ev("Mars/Olympus"), IST_START, org("Asia/Kolkata"))
    assert "30 Dec 2026, 11:00 AM Asia/Kolkata" in body
    assert "Mars/Olympus" not in body


def test_the_event_zone_wins_over_the_organizations():
    body = created_html(ev("America/New_York"), datetime(2027, 1, 15, 15, 0, tzinfo=UTC),
                        org("Asia/Kolkata"))
    assert "15 Jan 2027, 10:00 AM America/New_York" in body
    assert "Asia/Kolkata" not in body


# ── unchanged behaviour ─────────────────────────────────────────────────────────────────

def test_an_unscheduled_event_still_says_not_scheduled():
    body = created_html(ev("Asia/Kolkata"), None, status="draft")
    assert "Not scheduled" in body
    assert "Draft" in body


def test_values_are_still_escaped():
    body = email_mod._event_created_html("<i>Bob</i>", "<b>Launch</b>", None, "UTC", "draft")
    assert "&lt;b&gt;Launch&lt;/b&gt;" in body and "&lt;i&gt;Bob&lt;/i&gt;" in body


@pytest.mark.parametrize("build", [
    lambda when: email_mod._event_created_html("Asha", "Launch", when, "UTC", "live"),
    lambda when: email_mod._self_host_html("Asha", "Launch", "Acme", when, "UTC", "https://x"),
])
def test_a_raw_datetime_is_refused_so_no_caller_can_reintroduce_the_bug(build):
    """The defect WAS formatting a datetime inside the template, where the event's zone is
    unknown. The templates now take the rendered text only."""
    with pytest.raises(TypeError):
        build(IST_START)


class _Captured:
    def __init__(self):
        self.calls = []

    def __call__(self, url, headers=None, json=None, timeout=None):
        self.calls.append(json or {})
        return SimpleNamespace(status_code=200, text="{}", raise_for_status=lambda: None)


def test_delivery_is_unchanged_same_recipient_and_subjects():
    cap = _Captured()
    starts, zone = rendered(ev("Asia/Kolkata"), IST_START)
    with patch.object(email_mod.settings, "RESEND_API_KEY", "test-key"), \
            patch.object(email_mod.httpx, "post", cap):
        email_mod.send_event_created_email("asha@example.com", "Asha", "Launch", starts, zone,
                                           "scheduled")
        sent = email_mod.send_self_host_confirmation_email(
            "asha@example.com", "Asha", "Launch", "Acme", starts, zone, "https://app.test/host")
    assert sent is True
    assert [c["subject"] for c in cap.calls] == ["Event created: Launch",
                                                 "You're hosting Launch on ZoikoStream"]
    assert all(c["to"] == ["asha@example.com"] for c in cap.calls)
    assert all("30 Dec 2026, 11:00 AM Asia/Kolkata" in c["html"] for c in cap.calls)


# ── end to end: POST /events and PATCH /hosts against the test database ─────────────────

class TestEndToEnd:
    """The real create and self-host flows, with the outbound mail captured (never sent)."""

    PASSWORD = "correct-horse-battery"

    @pytest.fixture
    def world(self):
        from app import ratelimit
        from app.db import SessionLocal
        from app.models import Organization, User
        from app.security import hash_password

        db = SessionLocal()
        made = {}
        try:
            organization = Organization(name=f"TzCo {uuid.uuid4().hex[:6]}", status="active",
                                        timezone="Europe/London")
            db.add(organization)
            db.flush()
            made["org"] = organization.id
            email = f"tz-{uuid.uuid4().hex[:10]}@example.com"
            user = User(org_id=organization.id, full_name="Asha", role="org_admin",
                        is_active=True, email=email, username=f"tz{uuid.uuid4().hex[:10]}",
                        password_hash=hash_password(self.PASSWORD), email_verified=True)
            db.add(user)
            db.flush()
            made["user"] = user.id
            organization.owner_user_id = user.id
            db.commit()
            ratelimit._HITS.clear()
            yield SimpleNamespace(email=email, user_id=user.id, org_id=organization.id)
        finally:
            self._cleanup(db, made)

    @staticmethod
    def _cleanup(db, made):
        from sqlalchemy import select
        from app.db import Base
        from app.models import AuditLog, Event, Organization, User
        try:
            db.rollback()
            if made.get("org"):
                o = db.get(Organization, made["org"])
                if o is not None:
                    o.owner_user_id = None
                    db.commit()
                ids = list(db.scalars(select(Event.id).where(Event.org_id == made["org"])))
                if ids:
                    for tbl in reversed(Base.metadata.sorted_tables):
                        for fk in tbl.foreign_keys:
                            if fk.column.table.name == "events" and tbl.name != "events":
                                db.execute(tbl.delete().where(fk.parent.in_(ids)))
                    db.query(Event).filter(Event.id.in_(ids)).delete(synchronize_session=False)
                db.query(AuditLog).filter(AuditLog.org_id == made["org"]).delete(
                    synchronize_session=False)
            if made.get("user"):
                # Logging in writes sign-in history (and the like) against the user: clear
                # every row that points at this one user before the user itself.
                for tbl in reversed(Base.metadata.sorted_tables):
                    if tbl.name in ("users", "organizations"):
                        continue
                    for fk in tbl.foreign_keys:
                        if fk.column.table.name == "users":
                            db.execute(tbl.delete().where(fk.parent == made["user"]))
                db.query(User).filter(User.id == made["user"]).delete(synchronize_session=False)
            if made.get("org"):
                db.query(Organization).filter(Organization.id == made["org"]).delete(
                    synchronize_session=False)
            db.commit()
        finally:
            db.close()

    def _client(self, world):
        from fastapi.testclient import TestClient
        from app import ratelimit
        from app.main import app
        c = TestClient(app)
        ratelimit._HITS.clear()
        with patch.object(email_mod.httpx, "post", _Captured()):
            r = c.post("/api/auth/login", json={"identifier": world.email,
                                                "password": self.PASSWORD})
        assert r.status_code == 200, r.text
        c.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        return c

    @staticmethod
    def _future(zone_name, hour, minute=0, days=21):
        """A start `days` ahead at a fixed LOCAL wall-clock time in `zone_name`."""
        z = ZoneInfo(zone_name)
        d = (datetime.now(z) + timedelta(days=days)).date()
        local = datetime(d.year, d.month, d.day, hour, minute, tzinfo=z)
        return local, local.astimezone(UTC)

    def _create(self, client, body):
        cap = _Captured()
        with patch.object(email_mod.settings, "RESEND_API_KEY", "test-key"), \
                patch.object(email_mod.httpx, "post", cap):
            r = client.post("/api/events", json=body)
        assert r.status_code in (200, 201), r.text
        created = [c for c in cap.calls if c.get("subject", "").startswith("Event created")]
        return r.json(), created

    @pytest.mark.parametrize("zone_name", ["Asia/Kolkata", "America/New_York"])
    def test_the_event_created_email_uses_the_selected_zone(self, world, zone_name):
        local, start_utc = self._future(zone_name, 11)
        client = self._client(world)
        event, created = self._create(client, {
            "title": "Q4 product launch", "status": "scheduled", "timezone": zone_name,
            "start_time": start_utc.isoformat(),
            "end_time": (start_utc + timedelta(hours=4)).isoformat()})

        assert len(created) == 1, "exactly one confirmation, as before"
        assert created[0]["to"] == [world.email]
        html = created[0]["html"]
        assert f"{local.strftime('%d %b %Y')}, 11:00 AM {zone_name}" in html
        assert f"{zone_name} ({local.strftime('%Z')}, UTC" in html
        if start_utc.hour != 11:
            assert start_utc.strftime("%I:%M %p") not in html, "no unlabelled UTC time"
        # Scheduling is untouched: the stored instant is exactly what was submitted.
        stored = datetime.fromisoformat(event["start_time"].replace("Z", "+00:00"))
        assert stored == start_utc
        assert event["timezone"] == zone_name

    def test_an_event_without_a_timezone_uses_the_organizations_labelled(self, world):
        local, start_utc = self._future("Europe/London", 9, 15)
        client = self._client(world)
        _, created = self._create(client, {
            "title": "No zone", "status": "scheduled", "start_time": start_utc.isoformat()})
        html = created[0]["html"]
        assert f"{local.strftime('%d %b %Y')}, 09:15 AM Europe/London" in html

    def test_the_self_host_confirmation_uses_the_selected_zone(self, world):
        local, start_utc = self._future("Asia/Kolkata", 11)
        client = self._client(world)
        event, _ = self._create(client, {
            "title": "Hosted launch", "status": "scheduled", "timezone": "Asia/Kolkata",
            "start_time": start_utc.isoformat()})
        cap = _Captured()
        with patch.object(email_mod.settings, "RESEND_API_KEY", "test-key"), \
                patch.object(email_mod.httpx, "post", cap):
            r = client.patch(f"/api/events/{event['id']}/hosts",
                             json={"user_ids": [str(world.user_id)]})
        assert r.status_code == 200, r.text
        mine = [c for c in cap.calls if c.get("subject", "").startswith("You're hosting")]
        assert len(mine) == 1
        assert f"{local.strftime('%d %b %Y')}, 11:00 AM Asia/Kolkata" in mine[0]["html"]
        assert "Asia/Kolkata (IST, UTC+05:30)" in mine[0]["html"]
        assert r.json()[0]["email_sent"] is True
