"""Go Live lifecycle over the REAL live WebSocket: go live -> reconnect -> end.

NOT a mocked test. It opens an actual WebSocket against the actual ASGI app, sends the real
`broadcast.golive` / `broadcast.end` actions through the real `mod.dispatch` permission gate,
and asserts on real Postgres rows. Nothing about LiveKit, the bus, authorization or the
broadcast service is stubbed.

WHY THIS EXISTS ALONGSIDE THE BROWSER SUITE: client/e2e/live-streaming.spec.js verifies the
same lifecycle end to end with real media, and its media assertions PASS (host publish
confirmed, viewer receives real video+audio). What it cannot do on a developer machine is get
past the LIVE badge on a *freshly opened* page more than ~20s after go-live, because:

  * `presence["publishing"]` has exactly ONE writer — the LiveKit webhook handler in
    routers/live.py, fired by LiveKit Cloud calling back into this server;
  * a local backend on 127.0.0.1 is not reachable from LiveKit Cloud, so that callback never
    arrives and `publishing` stays 0;
  * broadcast.health_of() then reports "down", and after DEGRADE_GRACE_SECONDS the sampler
    marks Event.status "degraded";
  * the watch page's STATUS_LABEL maps only live/ended, so "degraded" renders as "Upcoming".

Media is genuinely flowing the whole time — the server simply never hears about it. That is an
environment limitation of running the media plane against Cloud while the control plane is on
localhost, not an application fault, so these tests assert the lifecycle through the control
plane, which is unaffected by it.

Run: `pytest test_golive_lifecycle.py`
"""

import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

# app.main first — see test_moderator_retirement.py for the pre-existing circular import.
import app.main as main_module
from app.db import SessionLocal
from app.models import (
    ORG_STATE_ACTIVE,
    AuditLog,
    BroadcastSession,
    Event,
    EventAssignment,
    LiveActivity,
    LiveRecording,
    Organization,
    Plan,
    Subscription,
    User,
)
from app.security import create_access_token


@pytest.fixture(autouse=True)
def _fresh_bus_client():
    """Same cross-module Redis-client-per-event-loop artefact documented in
    test_live_socket_org_state.py."""
    from app.services import bus
    bus._redis = None
    yield
    bus._redis = None


@pytest.fixture
def host_event():
    """Mirrors server/e2e_fixtures.py exactly: platform role "host" (NOT org_admin, so the
    EventAssignment is the only thing granting broadcast control) and an event that passes
    the commercial go-live gate — published, public, no registration, and crucially NO
    assigned speaker, since golive_readiness blocks on a speaker who has not consented."""
    db = SessionLocal()
    made = {}
    try:
        org = Organization(name=f"gl-org-{uuid.uuid4().hex[:8]}", status=ORG_STATE_ACTIVE)
        db.add(org)
        db.flush()
        plan = Plan(
            name="Go Live test plan", slug=f"golive-test-{uuid.uuid4().hex[:8]}",
            max_storage_gb=50, max_streaming_hours=20, max_concurrent_streams=5,
        )
        db.add(plan)
        db.flush()
        subscription = Subscription(org_id=org.id, plan_id=plan.id, status="active", seats=1)
        db.add(subscription)
        db.flush()
        host = User(org_id=org.id, full_name="GL Host", role="host", is_active=True,
                    email=f"gl-host-{uuid.uuid4().hex[:10]}@example.com",
                    username=f"glhost{uuid.uuid4().hex[:10]}", password_hash="x",
                    email_verified=True)
        viewer = User(org_id=org.id, full_name="GL Viewer", role="viewer", is_active=True,
                      email=f"gl-view-{uuid.uuid4().hex[:10]}@example.com",
                      username=f"glview{uuid.uuid4().hex[:10]}", password_hash="x",
                      email_verified=True)
        db.add_all([host, viewer])
        db.flush()
        ev = Event(org_id=org.id, created_by=host.id, title="Go Live lifecycle test",
                   status="published", visibility="public", registration_required=False,
                   chat_enabled=True, qa_enabled=True, polls_enabled=True)
        db.add(ev)
        db.flush()
        db.add(EventAssignment(event_id=ev.id, user_id=host.id, role="host"))
        db.commit()
        made = {"org_id": org.id, "event_id": ev.id, "plan_id": plan.id,
                "subscription_id": subscription.id,
                "host_token": create_access_token(host, True),
                "viewer_token": create_access_token(viewer, True)}
        yield made
    finally:
        if made:
            eid, oid = made["event_id"], made["org_id"]
            db.execute(delete(LiveRecording).where(LiveRecording.event_id == eid))
            db.execute(delete(BroadcastSession).where(BroadcastSession.event_id == eid))
            db.execute(delete(EventAssignment).where(EventAssignment.event_id == eid))
            db.execute(delete(LiveActivity).where(LiveActivity.event_id == eid))
            db.execute(delete(Event).where(Event.id == eid))
            db.execute(delete(User).where(User.org_id == oid))
            db.execute(delete(Subscription).where(Subscription.id == made["subscription_id"]))
            db.execute(delete(Organization).where(Organization.id == oid))
            db.execute(delete(Plan).where(Plan.id == made["plan_id"]))
            db.commit()
        db.close()


def _url(event_id, token):
    return f"/api/live/events/{event_id}/ws?token={token}"


def _drain_for(ws, channel, type_, budget=40):
    """Read frames until the wanted envelope arrives. The socket multiplexes many channels,
    so the answer to an action is rarely the very next frame."""
    for _ in range(budget):
        env = ws.receive_json()
        if env.get("channel") == channel and env.get("type") == type_:
            return env
    return None


def _db_state(event_id):
    db = SessionLocal()
    try:
        ev = db.get(Event, event_id)
        sessions = db.scalars(
            select(BroadcastSession).where(BroadcastSession.event_id == event_id)).all()
        return {
            "event_status": ev.status,
            "sessions": len(sessions),
            "open_sessions": sum(1 for s in sessions if s.ended_at is None),
            "live_sessions": sum(1 for s in sessions if s.status == "live"),
            # "active" = started and not yet stopped, the same shape the browser suite's
            # dbState() helper uses.
            "active_recordings": len(db.scalars(
                select(LiveRecording).where(LiveRecording.event_id == event_id,
                                            LiveRecording.status.in_(("recording", "paused")))
            ).all()),
        }
    finally:
        db.close()


# ── Phase 2: Go Live ──────────────────────────────────────────────────────────────────────

def test_host_goes_live_over_the_real_socket(host_event):
    """The full authorized path: snapshot -> can_host -> broadcast.golive -> DB is live.
    Also pins the reported bug that recording must NOT auto-start on go-live."""
    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        snap = ws.receive_json()
        assert (snap["channel"], snap["type"]) == ("moderator", "snapshot")
        assert snap["data"]["you"]["can_host"] is True

        ws.send_json({"action": "broadcast.golive", "payload": {}})
        update = _drain_for(ws, "broadcast", "broadcast.update")
        assert update is not None, "no broadcast.update came back from broadcast.golive"
        assert update["data"]["status"] == "live"

    state = _db_state(host_event["event_id"])
    assert state["event_status"] == "live", "Event.status did not become live"
    assert state["live_sessions"] == 1, "expected exactly one live BroadcastSession"
    assert state["active_recordings"] == 0, "recording auto-started on Go Live"


def test_a_non_host_cannot_go_live(host_event):
    """The authorization boundary that matters most: a signed-in viewer in the SAME org, on
    the same event, must be refused broadcast control — and refused by the server, not by the
    UI hiding a button."""
    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["viewer_token"])) as ws:
        snap = ws.receive_json()
        assert snap["data"]["you"]["can_host"] is False
        ws.send_json({"action": "broadcast.golive", "payload": {}})
        err = _drain_for(ws, "moderator", "error")
        assert err is not None, "viewer's broadcast.golive was not refused"
        assert "host" in err["data"]["message"].lower()

    assert _db_state(host_event["event_id"])["event_status"] != "live"


# ── Phase 7: reconnect / refresh ──────────────────────────────────────────────────────────

def test_reconnecting_restores_state_without_a_duplicate_session(host_event):
    """What a browser refresh does: drop the socket, open a new one. The rebuilt snapshot must
    carry the SAME live broadcast and the same authority, and going live again must NOT open a
    second session (the guard against duplicate/stale publishing sessions)."""
    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.golive", "payload": {}})
        assert _drain_for(ws, "broadcast", "broadcast.update") is not None
    after_first = _db_state(host_event["event_id"])
    assert after_first["event_status"] == "live"

    # Reconnect, exactly as a refreshed page would.
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        snap = ws.receive_json()
        assert (snap["channel"], snap["type"]) == ("moderator", "snapshot")
        assert snap["data"]["you"]["can_host"] is True, "authority was not recalculated on reconnect"
        assert snap["data"]["broadcast"]["status"] == "live", \
            "the rebuilt snapshot lost the live broadcast state"
        # A second go-live on an already-live event must be idempotent, not a new session.
        ws.send_json({"action": "broadcast.golive", "payload": {}})
        _drain_for(ws, "broadcast", "broadcast.update")

    after_reconnect = _db_state(host_event["event_id"])
    assert after_reconnect["open_sessions"] == 1, \
        f"reconnect created a duplicate session: {after_reconnect}"
    assert after_reconnect["event_status"] == "live"


# ── Phase 8: End Event ────────────────────────────────────────────────────────────────────

def test_end_event_closes_everything(host_event):
    """End Event must transition the event, close the session and leave nothing active — the
    stale-session/stale-recording check."""
    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.golive", "payload": {}})
        assert _drain_for(ws, "broadcast", "broadcast.update") is not None
        assert _db_state(host_event["event_id"])["event_status"] == "live"

        ws.send_json({"action": "broadcast.end", "payload": {}})
        ended = _drain_for(ws, "broadcast", "broadcast.update")
        assert ended is not None, "no broadcast.update came back from broadcast.end"
        assert ended["data"]["status"] == "ended"

    final = _db_state(host_event["event_id"])
    assert final["event_status"] == "ended", f"event did not end: {final}"
    assert final["open_sessions"] == 0, "a BroadcastSession remained open after End Event"
    assert final["active_recordings"] == 0, "a recording remained active after End Event"


def test_emergency_stop_before_going_live_cancels_the_countdown(host_event):
    """Dec 23 report #3: Emergency stop during a countdown answered "There's no broadcast to end"
    and left the countdown in place, so the console went on to Go Live anyway."""
    client = TestClient(main_module.app)
    url = _url(host_event["event_id"], host_event["host_token"])
    with client.websocket_connect(url) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.countdown", "payload": {"seconds": 60}})
        assert _drain_for(ws, "broadcast", "broadcast.countdown") is not None
        ws.send_json({"action": "broadcast.emergency_stop", "payload": {}})
        stopped = _drain_for(ws, "broadcast", "broadcast.stopped")
        assert stopped is not None and "countdown" in stopped["data"]["message"]

    # A console opened afterwards must not find the old deadline and act on it.
    with client.websocket_connect(url) as ws:
        assert not ws.receive_json()["data"]["countdown_until"]

    state = _db_state(host_event["event_id"])
    assert state["event_status"] == "published", "the event itself is untouched and can still go live"
    assert state["sessions"] == 0


def test_a_countdown_is_spent_once_the_event_is_live(host_event):
    """Audit, Dec 24: the deadline stayed behind after Go Live, so a console refreshed before it
    passed showed "Going live in" over a live event and, if the host had paused, resumed it."""
    client = TestClient(main_module.app)
    url = _url(host_event["event_id"], host_event["host_token"])
    with client.websocket_connect(url) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.countdown", "payload": {"seconds": 60}})
        frame = _drain_for(ws, "broadcast", "broadcast.countdown")
        assert frame["data"]["seconds"] == 60, "the console counts this down, not the deadline"
    with client.websocket_connect(url) as ws:
        snap = ws.receive_json()
        # What a refreshed console works from: the deadline and this server's time, side by side.
        left = datetime.fromisoformat(snap["data"]["countdown_until"]).timestamp() - snap["ts"]
        assert 0 < left <= 60
        ws.send_json({"action": "broadcast.golive", "payload": {}})
        assert _drain_for(ws, "broadcast", "broadcast.update") is not None
    with client.websocket_connect(url) as ws:
        assert not ws.receive_json()["data"]["countdown_until"]


# ── Emergency stop on an event left live with no broadcast ────────────────────────────────

def _strand(host_event, status="live"):
    """Leave the event the way services/broadcast._retire_stale_session does: its session closed
    by the platform, Event.status untouched."""
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        db.add(BroadcastSession(event_id=host_event["event_id"], org_id=host_event["org_id"],
                                status="ended", started_at=now, ended_at=now,
                                ended_reason="stale_event"))
        db.execute(update(Event).where(Event.id == host_event["event_id"]).values(status=status))
        db.commit()
    finally:
        db.close()


def _emergency_audit(event_id):
    db = SessionLocal()
    try:
        return db.scalars(select(AuditLog).where(
            AuditLog.action == "live.broadcast.emergency_stop",
            AuditLog.target_id == str(event_id)).order_by(AuditLog.created_at)).all()
    finally:
        db.close()


@pytest.mark.parametrize("status", ["live", "degraded"])
def test_emergency_stop_ends_an_event_left_live_with_no_broadcast(host_event, status):
    """Audit, Dec 24: the host was told "Nothing was on air" while the event stayed live for
    every viewer, with End Event unavailable and nothing else that would ever end it."""
    _strand(host_event, status)
    client = TestClient(main_module.app)
    url = _url(host_event["event_id"], host_event["host_token"])
    with client.websocket_connect(url) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.emergency_stop", "payload": {}})
        # Viewers and every console learn it the way they learn of any other end.
        ended = _drain_for(ws, "broadcast", "broadcast.update")
        assert (ended["data"]["status"], ended["data"]["ended_reason"]) == ("ended", "emergency_stop")
        message = _drain_for(ws, "broadcast", "broadcast.stopped")["data"]["message"]
        assert "marked live" in message and "ended" in message
        assert "Nothing was on air" not in message

    state = _db_state(host_event["event_id"])
    assert state["event_status"] == "ended" and state["open_sessions"] == 0
    [entry] = _emergency_audit(host_event["event_id"])
    assert entry.meta["event_ended"] is True and entry.meta["on_air"] is False

    # Pressed again, there is nothing left to end, and the answer says that instead.
    with client.websocket_connect(url) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.emergency_stop", "payload": {}})
        assert "Nothing was on air" in _drain_for(ws, "broadcast", "broadcast.stopped")["data"]["message"]
    assert _db_state(host_event["event_id"])["event_status"] == "ended"


@pytest.mark.parametrize("status", ["draft", "scheduled", "ready_to_arm", "armed", "cancelled"])
def test_emergency_stop_never_moves_an_event_that_is_not_on_air(host_event, status):
    _strand(host_event, status)
    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.emergency_stop", "payload": {}})
        assert "Nothing was on air" in _drain_for(ws, "broadcast", "broadcast.stopped")["data"]["message"]
    assert _db_state(host_event["event_id"])["event_status"] == status
    assert _emergency_audit(host_event["event_id"])[0].meta["event_ended"] is False


@pytest.mark.parametrize("closed", [True, False])
@pytest.mark.parametrize("status", ["published", "live"])
def test_emergency_stop_only_says_the_room_was_closed_when_it_was(host_event, monkeypatch, status, closed):
    """Closing the room fails when the media server can't be reached. The event still stops, but
    the host must not be told people were disconnected when they may not have been."""
    from app.services import broadcast as bc

    async def close_room(_room):
        return closed

    monkeypatch.setattr(bc.livekit, "close_room", close_room)
    if status == "live":
        _strand(host_event, status)
    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.emergency_stop", "payload": {}})
        message = _drain_for(ws, "broadcast", "broadcast.stopped")["data"]["message"]
    assert ("room was closed" in message) is closed
    assert _db_state(host_event["event_id"])["event_status"] == ("ended" if status == "live" else status)
    assert _emergency_audit(host_event["event_id"])[0].meta["room_closed"] is closed


def test_a_non_host_cannot_end_a_stranded_event(host_event):
    _strand(host_event)
    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["viewer_token"])) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.emergency_stop", "payload": {}})
        assert "host" in _drain_for(ws, "moderator", "error")["data"]["message"].lower()
    assert _db_state(host_event["event_id"])["event_status"] == "live"


def test_a_stranded_event_can_still_be_resumed_instead(host_event):
    """Ending is the host's choice, not the only way out: Go Live opens a new broadcast."""
    _strand(host_event)
    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.golive", "payload": {}})
        assert _drain_for(ws, "broadcast", "broadcast.update")["data"]["status"] == "live"
    state = _db_state(host_event["event_id"])
    assert state["event_status"] == "live" and state["open_sessions"] == 1


def test_emergency_stop_sees_a_broadcast_that_started_at_the_same_moment(host_event, monkeypatch):
    """The first look finds no session because a colleague's Go Live is still committing. It must
    stop that broadcast properly, not mistake the event for a stranded one."""
    from app.services import broadcast as bc

    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.golive", "payload": {}})
        assert _drain_for(ws, "broadcast", "broadcast.update") is not None

        real, looks = bc._current_session, []

        def late(db, ctx):
            looks.append(1)
            return None if len(looks) == 1 else real(db, ctx)

        monkeypatch.setattr(bc, "_current_session", late)
        # The recording lookup and the stop itself are the only callers on this path.
        monkeypatch.setattr(bc, "_stop_recording_rows", _no_recordings)
        ws.send_json({"action": "broadcast.emergency_stop", "payload": {}})
        ended = _drain_for(ws, "broadcast", "broadcast.update")
        assert ended["data"]["status"] == "ended" and ended["data"]["id"], "the real session was ended"

    monkeypatch.undo()
    assert len(looks) >= 2
    state = _db_state(host_event["event_id"])
    assert state["event_status"] == "ended" and state["open_sessions"] == 0


async def _no_recordings(_ctx, _now):
    return []


def test_a_non_host_cannot_end_the_broadcast(host_event):
    """The other half of the boundary, on the action that destroys a live event."""
    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.golive", "payload": {}})
        assert _drain_for(ws, "broadcast", "broadcast.update") is not None

    with client.websocket_connect(_url(host_event["event_id"], host_event["viewer_token"])) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.end", "payload": {}})
        err = _drain_for(ws, "moderator", "error")
        assert err is not None, "viewer's broadcast.end was not refused"

    assert _db_state(host_event["event_id"])["event_status"] == "live", \
        "a viewer managed to end the broadcast"


def _poll_db_state(event_id, settle=2.0, interval=0.1):
    """_db_state after giving the server a moment to act on the action just sent.

    Asserting the ABSENCE of a row needs a settle window, not a retry-until-true: returning
    early on the first "still zero" read would pass simply by looking before the server got
    there. This keeps reading for `settle` seconds and returns the state as soon as anything
    appears (so the failing case is fast) or at the end of the window (so the passing case is
    honest).
    """
    import time
    deadline = time.monotonic() + settle
    state = _db_state(event_id)
    while time.monotonic() < deadline:
        if state["open_sessions"] or state["event_status"] == "live":
            return state
        time.sleep(interval)
        state = _db_state(event_id)
    return state


@pytest.mark.parametrize("pre_status", ["draft", "ready_to_arm", "cancelled"])
def test_go_live_from_a_non_publishable_status_is_refused_not_silently_half_live(
        host_event, pre_status):
    """The silent "host is live, every viewer is dark" desync.

    services/broadcast.py::_golive's work() only writes `Event.status = "live"` when the
    current status is in its own whitelist (published/scheduled/armed/degraded). For any
    OTHER pre-live state it skipped that write while still creating a live BroadcastSession,
    setting bus state to "live" and returning broadcast.update — so the host console showed
    Live and the producer genuinely published media into the LiveKit room, while
    routers/events.py::watch_event kept `can_stream` False (it requires live/degraded) and
    handed every viewer a NULL livekit_token.

    Nothing errored on either side, which is what made it so hard to see: the host has a
    working camera and a "Live" badge, and viewers get a page with no video and no message.

    The contract pinned here is twofold, and the second half is the one that matters:
      1. the host gets a VISIBLE refusal (host/broadcast.error, rendered by
         useLiveEvent.js's goLiveError), and
      2. NO BroadcastSession is opened — a refused go-live must not leave a half-started
         broadcast behind for the host to publish into.

    Parametrised over real statuses Go Live must refuse rather than one example: an
    unpublished draft, ready_to_arm (it must be armed first) and a cancelled event
    (models/event.py EVENT_STATUSES; "rehearsal" was retired as a status nothing set).
    """
    db = SessionLocal()
    try:
        db.execute(update(Event)
                   .where(Event.id == host_event["event_id"])
                   .values(status=pre_status))
        db.commit()
    finally:
        db.close()

    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        snap = ws.receive_json()
        assert (snap["channel"], snap["type"]) == ("moderator", "snapshot")

        ws.send_json({"action": "broadcast.golive", "payload": {}})

        # The DB check comes FIRST, and deliberately so. _drain_for blocks on receive_json()
        # when the frame it wants never arrives, so leading with the frame assertion would
        # make a REGRESSION hang until pytest-timeout kills it rather than say what broke.
        # Under the bug the session row appears almost immediately, so polling for its
        # ABSENCE fails fast and names the actual defect.
        state = _poll_db_state(host_event["event_id"])
        assert state["open_sessions"] == 0, (
            "a BroadcastSession was opened for a REFUSED go-live — the host would publish "
            "real media into a room no viewer can ever be issued a token for")
        assert state["event_status"] == pre_status, \
            f"Event.status moved off {pre_status!r} despite the go-live being refused"

        err = _drain_for(ws, "host", "broadcast.error")
        assert err is not None, (
            f"go live from {pre_status!r} produced no visible refusal — the host would see "
            "'Live' while every viewer is refused a stream token")
        assert "go live" in err["data"]["error"].lower()


def test_go_live_from_published_still_moves_the_event_status(host_event):
    """The other side of the guard above: the ordinary path must be untouched.

    Specifically that Event.status — not just the BroadcastSession — reaches "live", since
    that column alone is what routers/events.py::watch_event gates the viewer's stream token
    on. A green broadcast.update with a stale Event.status is the exact failure this pins.
    """
    client = TestClient(main_module.app)
    with client.websocket_connect(_url(host_event["event_id"], host_event["host_token"])) as ws:
        ws.receive_json()
        ws.send_json({"action": "broadcast.golive", "payload": {}})
        assert _drain_for(ws, "broadcast", "broadcast.update") is not None

    state = _db_state(host_event["event_id"])
    assert state["event_status"] == "live", \
        "Event.status did not reach live — viewers would be refused a stream token"
    assert state["open_sessions"] == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
