"""Cancelling an upcoming event tells its registered attendees (bug report #20).

── THE BUG ─────────────────────────────────────────────────────────────────────────────
"Cancellation emails are not sent for events or items tied to the Q4 product launch
scheduled on 2026-12-24." Expected: "Automated cancellation notification emails should be
triggered and delivered to registered attendees whenever a scheduled event is canceled."

Cancel Event (EventLifecycleActions.jsx) is PATCH /events/{id} {"status": "cancelled"}.
update_event committed the status and then ran its notifiers - schedule change (LVE-008),
approval (LVE-003), activation (LVE-009), completion (LVE-011) - none of which is about a
cancellation, so nobody was told. services/event_ops.py's docstring names a
`notify_canceled` guard; it was never written. The LVE-010 incident "canceled" notice that
does exist is an operator message to the event owner and team, and only when someone opens
and cancels an incident - never to an attendee.

── THE FIX ─────────────────────────────────────────────────────────────────────────────
event_ops.notify_event_cancelled, called by update_event only on a COMMITTED transition
into "cancelled" from an announced status (crud.event.UPCOMING_STATUSES: published,
scheduled, ready_to_arm, armed). One message per registered attendee with a deliverable
address (a name-only registration's `.invalid` placeholder is skipped, as the registration
confirmation already does). LVE-010, Class A. A draft was never shown to an audience, so
cancelling one mails nobody. Recorded once in the LVE ledger, so a repeat sends nothing.

The email carries no link: the cancellation is the whole message, and an attendee's only
personal link is an invitation secret, which no LVE template accepts.
"""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import app.email as email_mod
from app.db import Base, SessionLocal
from app.models import (
    AuditLog,
    Event,
    EventLifecycleEvent,
    EventRegistration,
    Organization,
    User,
)

UTC = timezone.utc
TITLE = "Q4 product launch"


class Outbox:
    """Every message the app hands to the mail layer, without it ever leaving the machine."""

    def __init__(self):
        self.messages = []

    def __call__(self, to, subject, html_body, text_body=None, *, sender=None, reply_to=None):
        self.messages.append({"to": to.lower(), "subject": subject, "html": html_body,
                              "text": text_body or ""})
        return True

    def cancellations(self):
        return [m for m in self.messages if "cancel" in m["subject"].lower()]

    def cancelled_to(self):
        return sorted(m["to"] for m in self.cancellations())


@pytest.fixture
def outbox():
    box = Outbox()
    with patch.object(email_mod, "_send", box):
        yield box


@pytest.fixture
def world():
    """An organization in India, its admin, and the reported event: an announced Q4 launch,
    11:00 AM IST two weeks out, with two attendees and one name-only (undeliverable)
    registration."""
    from starlette.testclient import TestClient
    import app.main as m
    from app.security import create_access_token, hash_password

    s = SessionLocal()
    made = {}
    try:
        o = Organization(name=f"CancelCo {uuid.uuid4().hex[:6]}", status="active",
                         timezone="Asia/Kolkata")
        s.add(o)
        s.flush()
        made["org"] = o.id
        admin = User(org_id=o.id, full_name="Cancel Admin", role="org_admin", is_active=True,
                     email=f"cx-{uuid.uuid4().hex[:10]}@example.com",
                     username=f"cx{uuid.uuid4().hex[:10]}", password_hash=hash_password("x"),
                     email_verified=True)
        s.add(admin)
        s.flush()
        made["admin"] = admin.id
        day = (datetime.now(UTC) + timedelta(days=14)).date()
        start = datetime(day.year, day.month, day.day, 5, 30, tzinfo=UTC)   # 11:00 IST
        ev = Event(org_id=o.id, created_by=admin.id, title=TITLE, status="scheduled",
                   timezone="Asia/Kolkata", visibility="public",
                   start_time=start, end_time=start + timedelta(hours=4))
        s.add(ev)
        s.flush()
        made["event"] = ev.id
        attendees = [f"att-{uuid.uuid4().hex[:10]}@example.com" for _ in range(2)]
        for i, address in enumerate(attendees):
            s.add(EventRegistration(event_id=ev.id, name=f"Attendee {i}", email=address))
        s.add(EventRegistration(event_id=ev.id, name="Name Only",
                                email=f"anon-{uuid.uuid4().hex}@no-email.invalid"))
        s.commit()

        client = TestClient(m.app)
        client.headers["Authorization"] = f"Bearer {create_access_token(admin, remember=False)}"
        yield {"client": client, "event": ev.id, "org": o.id, "start": start,
               "attendees": sorted(attendees)}
    finally:
        try:
            s.rollback()
            if made.get("org"):
                ids = [e.id for e in s.query(Event).filter(Event.org_id == made["org"])]
                if ids:
                    for tbl in reversed(Base.metadata.sorted_tables):
                        for fk in tbl.foreign_keys:
                            if fk.column.table.name == "events" and tbl.name != "events":
                                s.execute(tbl.delete().where(fk.parent.in_(ids)))
                    s.query(Event).filter(Event.id.in_(ids)).delete(synchronize_session=False)
                s.query(EventLifecycleEvent).filter(
                    EventLifecycleEvent.org_id == made["org"]).delete(synchronize_session=False)
                s.query(AuditLog).filter(AuditLog.org_id == made["org"]).delete(
                    synchronize_session=False)
            if made.get("admin"):
                s.query(User).filter(User.id == made["admin"]).delete(synchronize_session=False)
            if made.get("org"):
                s.query(Organization).filter(Organization.id == made["org"]).delete(
                    synchronize_session=False)
            s.commit()
        finally:
            s.close()


def _set_status(event_id, status_):
    s = SessionLocal()
    try:
        s.get(Event, event_id).status = status_
        s.commit()
    finally:
        s.close()


def _cancel(world):
    return world["client"].patch(f"/api/events/{world['event']}", json={"status": "cancelled"})


def _status_of(event_id):
    s = SessionLocal()
    try:
        return s.get(Event, event_id).status
    finally:
        s.close()


# ── the reported failure ────────────────────────────────────────────────────────────────

def test_cancelling_the_scheduled_launch_emails_every_registered_attendee(world, outbox):
    resp = _cancel(world)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"
    # THE BUG: this list was empty.
    assert outbox.cancelled_to() == world["attendees"]


@pytest.mark.parametrize("announced", ["published", "scheduled", "ready_to_arm", "armed"])
def test_every_announced_status_tells_its_attendees(world, outbox, announced):
    _set_status(world["event"], announced)
    assert _cancel(world).status_code == 200
    assert outbox.cancelled_to() == world["attendees"]


# ── what the attendee reads ─────────────────────────────────────────────────────────────

def test_the_message_says_it_will_not_take_place_and_when_it_was_due(world, outbox):
    _cancel(world)
    msg = outbox.cancellations()[0]
    assert TITLE in msg["subject"]
    for part in (msg["html"], msg["text"]):            # both alternatives, as LVE requires
        assert TITLE in part
        assert "won't take place" in part or "won&#x27;t take place" in part
        assert "11:00 AM" in part                      # the event's own zone, not 05:30 UTC
        assert "Asia/Kolkata (IST, UTC+05:30)" in part


def test_the_message_greets_the_attendee_by_their_registered_name(world, outbox):
    _cancel(world)
    texts = [m["text"] for m in outbox.cancellations()]
    for name in ("Attendee 0", "Attendee 1"):
        assert sum(f"Hi {name}," in t for t in texts) == 1, name


def test_the_message_carries_no_credential_and_no_organizer_console_link(world, outbox):
    _cancel(world)
    for msg in outbox.cancellations():
        body = msg["html"] + msg["text"]
        assert "/organization/" not in body            # an attendee has no console
        assert "invite=" not in body and "token" not in body.lower()


def test_a_name_only_registration_is_not_mailed(world, outbox):
    _cancel(world)
    assert not [m for m in outbox.cancellations() if m["to"].endswith(".invalid")]


# ── when nobody is told ────────────────────────────────────────────────────────────────

def test_cancelling_a_draft_mails_no_one(world, outbox):
    # A draft was never shown to an audience (viewer_status_of hides it).
    _set_status(world["event"], "draft")
    assert _cancel(world).status_code == 200
    assert outbox.cancellations() == []


def test_an_event_with_no_registrations_is_still_cancelled(world, outbox):
    s = SessionLocal()
    try:
        s.query(EventRegistration).filter(
            EventRegistration.event_id == world["event"]).delete()
        s.commit()
    finally:
        s.close()
    assert _cancel(world).status_code == 200
    assert _status_of(world["event"]) == "cancelled"
    assert outbox.cancellations() == []


def test_saving_a_cancelled_event_again_sends_nothing_more(world, outbox):
    _cancel(world)
    first = len(outbox.cancellations())
    assert _cancel(world).status_code == 200           # cancelled -> cancelled is a no-op
    assert len(outbox.cancellations()) == first == 2


def test_other_status_changes_send_no_cancellation(world, outbox):
    _set_status(world["event"], "published")
    resp = world["client"].patch(f"/api/events/{world['event']}", json={"status": "scheduled"})
    assert resp.status_code == 200, resp.text
    assert outbox.cancellations() == []


def test_a_refused_cancel_sends_nothing(world, outbox):
    # A live event can't be cancelled (end the broadcast instead): nothing was committed.
    _set_status(world["event"], "live")
    assert _cancel(world).status_code == 400
    assert _status_of(world["event"]) == "live"
    assert outbox.cancellations() == []


def test_a_provider_outage_does_not_undo_the_cancellation(world):
    import httpx

    def down(*_a, **_k):
        raise httpx.ConnectError("simulated Resend outage")

    with patch.object(email_mod.settings, "RESEND_API_KEY", "re_test_local_only"), \
            patch.object(email_mod.httpx, "post", down):
        resp = _cancel(world)
    assert resp.status_code == 200
    assert _status_of(world["event"]) == "cancelled"


# ── the notifier itself ─────────────────────────────────────────────────────────────────

def test_the_notice_is_recorded_once_in_the_lve_ledger(world, outbox):
    from app.services import event_ops

    _cancel(world)
    s = SessionLocal()
    try:
        rows = s.query(EventLifecycleEvent).filter(
            EventLifecycleEvent.event_id == world["event"],
            EventLifecycleEvent.family == "LVE-010").all()
        assert [r.transition for r in rows] == ["cancelled_audience"]
        # Called again for the same event (a retried request), it queues nothing.
        ev = s.get(Event, world["event"])
        assert event_ops.notify_event_cancelled(s, _Inline(), ev, previous_status="scheduled") == 0
    finally:
        s.close()
    assert len(outbox.cancellations()) == 2


def test_the_notifier_refuses_an_event_that_is_not_cancelled(world, outbox):
    # Cancellation is never inferred: a broadcast ending is not one.
    from app.services import event_ops

    s = SessionLocal()
    try:
        ev = s.get(Event, world["event"])
        for status_ in ("scheduled", "live", "ended"):
            ev.status = status_
            s.commit()
            assert event_ops.notify_event_cancelled(
                s, _Inline(), ev, previous_status="scheduled") == 0, status_
    finally:
        s.close()
    assert outbox.cancellations() == []


def test_the_template_accepts_no_secret():
    import inspect

    banned = ("token", "secret", "key", "password", "credential", "jwt", "livekit", "url")
    for param in inspect.signature(email_mod.send_event_cancelled_email).parameters:
        assert not any(b in param.lower() for b in banned), param


class _Inline:
    def add_task(self, fn, *args, **kwargs):
        fn(*args, **kwargs)
