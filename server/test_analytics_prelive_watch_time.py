"""Organization analytics: a pre-show visit is not stream watch time (bug #15).

── THE BUG ─────────────────────────────────────────────────────────────────────────────
Analytics > Overview (Last 30 days) read Playback starts 00 and Registration attendance 0%
(0 of 2), and no stream had gone live in the window - yet Avg watch time read 2m 54s (2.9m on
Attendance) and Estimated attendees read 1.

A viewer who opens an event's watch page joins the event's live channel straight away, on the
pre-show screen, whether or not anything is on air. Three records follow, none of which knows
whether a broadcast was running:

  * the viewer-session ledger (bus.presence_upsert -> session_record_join), which watch time
    and peak concurrency are computed from;
  * the 15s sampler's AnalyticsSnapshot rows, written whenever people are present - including
    while the host's studio is only in preview - and the preview session's peak_viewers;
  * the summary bus.session_finalize computes when the room closes (presence_clear), which
    analytics reads as a measured summary.

So 174 seconds on the pre-show screen became "2m 54s" of watch time and one attendee. An
invitee opening a private event's page (EventRegistration.claimed_at) was an attendee too.

── THE RULE ────────────────────────────────────────────────────────────────────────────
The one services/audience.record_leave already applies to the Audience counters: "a page left
open on the pre-show screen or the replay page earns nothing." BroadcastSession.started_at is
set only at go-live, so an event none of whose sessions has it never went on air: it has no
stream watch time and no stream audience. It reads 0 when anything was recorded, and stays
"not measured" when nothing was. An event that did go on air is reported as recorded.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker


@compiles(PGUUID, "sqlite")
def _pg_uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


from app.db import Base
import app.models  # noqa: F401  - registers every table
from app.models.event import Event, EventRegistration
from app.models.live import AnalyticsSnapshot, BroadcastSession
from app.models.organization import Organization
from app.services import bus
from app.services import org as org_svc
from app.services import watch_time as wt

UTC = timezone.utc
T0 = 1_800_000_000.0          # a fixed instant for the pure-function cases


def viewer(identity, joined, left, **kw):
    return {"identity": identity, "role": "viewer", "joined_at": joined, "last_seen": left,
            "left_at": left, **kw}


def bs(started=None, ended=None, peak=0, status="ended"):
    return SimpleNamespace(started_at=started, ended_at=ended, peak_viewers=peak, status=status)


# ── 1. what "went on air" means ─────────────────────────────────────────────────────────

def test_only_a_session_with_a_go_live_time_went_on_air():
    """started_at is written only at go-live (broadcast.py); a preview or a studio opened and
    closed again never has it."""
    assert wt.went_on_air([bs(status="preview"), bs(status="ended")]) is False
    assert wt.went_on_air([]) is False and wt.went_on_air(None) is False
    started = datetime.fromtimestamp(T0, UTC)
    assert wt.went_on_air([bs(status="preview"), bs(started, status="live")]) is True
    assert wt.went_on_air([bs(started, started + timedelta(minutes=30))]) is True


# ── 2. every source, for an event that never went on air ───────────────────────────────

PRE_SHOW_SUMMARY = {"measured": True, "total_watch_seconds": 174, "average_watch_seconds": 174,
                    "watch_hours": 174 / 3600, "viewer_count": 1, "peak_concurrent": 1}


def _sources(source):
    kw = {"sessions": [], "snaps": [], "summary_override": None}
    if source == "ledger":
        kw["sessions"] = [viewer("v1", T0, T0 + 174)]
    elif source == "snapshots":
        kw["snaps"] = [SimpleNamespace(viewers=1, created_at=None) for _ in range(12)]
    else:
        kw["summary_override"] = dict(PRE_SHOW_SUMMARY)
    return kw


@pytest.mark.parametrize("source", ["ledger", "snapshots", "summary"])
def test_no_source_turns_a_pre_show_visit_into_watch_time(source):
    agg = wt.aggregate_event_watch_time("e1", now_ts=T0 + 600, on_air=False, **_sources(source))
    assert agg["measured"] is True, "something was recorded, so this is a measured zero"
    assert agg["total_watch_seconds"] == 0 and agg["average_watch_seconds"] == 0
    assert agg["watch_hours"] == 0.0
    assert agg["viewer_count"] == 0 and agg["peak_concurrent"] == 0


def test_nothing_recorded_stays_not_measured():
    agg = wt.aggregate_event_watch_time("e1", sessions=[], snaps=[], now_ts=T0, on_air=False)
    assert agg["measured"] is False and agg["total_watch_seconds"] is None


def test_staff_and_the_waiting_room_are_not_a_recording_of_viewers():
    """Only rows the calculator would count make the zero a measured one."""
    agg = wt.aggregate_event_watch_time(
        "e1", now_ts=T0 + 600, on_air=False,
        sessions=[{"identity": "h", "role": "host", "joined_at": T0, "left_at": T0 + 60},
                  viewer("w", T0, T0 + 60, waiting=True)])
    assert agg["measured"] is False and agg["watch_hours"] is None


@pytest.mark.parametrize("on_air", [None, True])
@pytest.mark.parametrize("source", ["ledger", "snapshots", "summary"])
def test_every_other_caller_and_a_live_event_are_unchanged(source, on_air):
    """No flag (the producer console, the post-event report) or an event that went on air:
    the figures are exactly what they were."""
    kw = _sources(source)
    before = wt.aggregate_event_watch_time("e1", now_ts=T0 + 600, **kw)
    after = wt.aggregate_event_watch_time("e1", now_ts=T0 + 600, on_air=on_air, **kw)
    assert after == before
    assert after["total_watch_seconds"] in (174, 180)


def test_the_event_report_row_reads_zero_and_no_peak():
    """The preview session's peak (the sampler raises it) and the snapshots' viewers are not an
    audience either."""
    agg = wt.build_event_analytics_aggregate(
        event_id="e1", sessions=[viewer("v1", T0, T0 + 174)],
        snaps=[SimpleNamespace(viewers=1, messages=0, questions=0, reactions=0)],
        b_sessions=[bs(peak=1, status="preview")], summary_override=dict(PRE_SHOW_SUMMARY),
        chat_count=3, now_ts=T0 + 600, on_air=False)
    assert agg["peak_viewers"] == 0 and agg["unique_viewers"] == 0
    assert agg["total_watch_seconds"] == 0 and agg["average_watch_seconds"] == 0
    assert agg["measurement_state"] == "measured_zero"
    assert agg["engagement_score"] is None


def test_a_live_event_keeps_its_audience():
    started = datetime.fromtimestamp(T0, UTC)
    kw = dict(event_id="e1", sessions=[viewer("v1", T0 + 60, T0 + 960)],
              snaps=[SimpleNamespace(viewers=2, messages=0, questions=0, reactions=0)],
              b_sessions=[bs(started, started + timedelta(minutes=30), peak=3)],
              now_ts=T0 + 3600)
    agg = wt.build_event_analytics_aggregate(on_air=True, **kw)
    assert agg == wt.build_event_analytics_aggregate(**kw)
    assert agg["peak_viewers"] == 3 and agg["total_watch_seconds"] == 900
    assert agg["measurement_state"] == "measured"


# ── 3. the reported organization, end to end through analytics() and attendance ────────

@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'prelive.sqlite'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def ledger(monkeypatch):
    """The bus, as the reported organization's Redis held it."""
    state = {"sessions": {}, "summaries": {}}
    monkeypatch.setattr(bus, "session_get_all_sync",
                        lambda e: list(state["sessions"].get(str(e), [])))
    monkeypatch.setattr(bus, "summary_get_sync", lambda e: state["summaries"].get(str(e)))
    return state


@pytest.fixture
def org(db):
    row = Organization(id=uuid.uuid4(), name="Acme", slug=f"acme-{uuid.uuid4().hex[:6]}")
    db.add(row)
    db.commit()
    return row


def _now():
    return datetime.now(UTC)


def make_event(db, org, title, *, start, status="scheduled", visibility="public",
               registration_required=False):
    ev = Event(id=uuid.uuid4(), org_id=org.id, created_by=uuid.uuid4(), title=title,
               start_time=start, status=status, visibility=visibility,
               registration_required=registration_required)
    db.add(ev)
    return ev


def pre_show_visit(db, ledger, ev, *, seconds=174):
    """One viewer waits `seconds` on the pre-show screen while the host's studio sits in
    preview, then the room closes. Every record that visit leaves, exactly as left."""
    start = ev.start_time - timedelta(minutes=5)
    db.add(BroadcastSession(id=uuid.uuid4(), event_id=ev.id, org_id=ev.org_id,
                            status="ended", started_at=None, ended_at=None, peak_viewers=1,
                            settings={}))
    for i in range(seconds // 15):
        db.add(AnalyticsSnapshot(id=uuid.uuid4(), event_id=ev.id, org_id=ev.org_id, viewers=1,
                                 participants=2, on_stage=1, messages=0, questions=0,
                                 reactions=0, hands=0,
                                 created_at=start + timedelta(seconds=15 * i)))
    ts = start.timestamp()
    ledger["sessions"][str(ev.id)] = [viewer("viewer:abc", ts, ts + seconds)]
    ledger["summaries"][str(ev.id)] = {**PRE_SHOW_SUMMARY, "total_watch_seconds": seconds,
                                       "average_watch_seconds": seconds,
                                       "watch_hours": seconds / 3600}


@pytest.fixture
def reported(db, org, ledger):
    """No stream went live in the window; two people registered; one opened the page early."""
    ev = make_event(db, org, "Q4 product launch", start=_now() - timedelta(days=2),
                    registration_required=True)
    for email in ("a@example.com", "b@example.com"):
        db.add(EventRegistration(id=uuid.uuid4(), event_id=ev.id, name="R", email=email))
    pre_show_visit(db, ledger, ev)
    db.commit()
    return ev


def test_the_overview_reads_zero_watch_time_and_no_audience(db, org, reported):
    out = org_svc.analytics(db, org, "30d")
    row = next(r for r in out["reports"] if r["id"] == str(reported.id))
    assert row["viewers"] == 0
    assert row["total_watch_seconds"] == 0 and row["average_watch_seconds"] == 0
    assert row["measurement_state"] == "measured_zero"
    assert out["summary"]["peak_viewers_summed"] == 0
    assert out["summary"]["watch_hours"] == 0.0
    assert out["summary"]["total_watch_seconds"] == 0


def test_attendance_reads_zero_attendees_and_zero_watch_time(db, org, reported):
    out = org_svc.audience_attendance(db, org, "30d")
    assert out["unique_attendees"] == 0, "was 1: the pre-show visitor"
    assert out["avg_watch_minutes"] == 0.0, "was 2.9: the 174s pre-show visit"


def test_a_claimed_invitation_to_a_stream_that_never_went_live_is_not_an_attendee(db, org,
                                                                                 ledger):
    ev = make_event(db, org, "Private briefing", start=_now() - timedelta(days=3),
                    visibility="private")
    db.add(EventRegistration(id=uuid.uuid4(), event_id=ev.id, name="I", email="i@example.com",
                             claimed_at=_now() - timedelta(days=3)))
    db.commit()
    assert org_svc.audience_attendance(db, org, "30d")["unique_attendees"] == 0


def test_a_claimed_invitation_to_a_stream_that_went_live_still_counts(db, org, ledger):
    start = _now() - timedelta(days=3)
    ev = make_event(db, org, "Private briefing", start=start, visibility="private",
                    status="ended")
    db.add(EventRegistration(id=uuid.uuid4(), event_id=ev.id, name="I", email="i@example.com",
                             claimed_at=start))
    db.add(BroadcastSession(id=uuid.uuid4(), event_id=ev.id, org_id=org.id, status="ended",
                            started_at=start, ended_at=start + timedelta(minutes=30),
                            peak_viewers=0, settings={}))
    db.commit()
    assert org_svc.audience_attendance(db, org, "30d")["unique_attendees"] == 1


def test_a_stream_that_went_live_keeps_its_figures_beside_one_that_did_not(db, org, ledger):
    start = _now() - timedelta(days=1)
    live = make_event(db, org, "Town hall", start=start, status="ended")
    db.add(BroadcastSession(id=uuid.uuid4(), event_id=live.id, org_id=org.id, status="ended",
                            started_at=start, ended_at=start + timedelta(minutes=30),
                            peak_viewers=2, settings={}))
    t = start.timestamp()
    ledger["sessions"][str(live.id)] = [viewer("viewer:abc", t + 60, t + 360),
                                        viewer("viewer:def", t + 60, t + 960)]
    quiet = make_event(db, org, "Rehearsal", start=start)
    pre_show_visit(db, ledger, quiet)
    db.commit()
    out = org_svc.analytics(db, org, "30d")
    row = next(r for r in out["reports"] if r["id"] == str(live.id))
    assert row["viewers"] == 2
    assert row["total_watch_seconds"] == 1200 and row["average_watch_seconds"] == 600
    # Only the live stream's audience reaches the summary.
    assert out["summary"]["peak_viewers_summed"] == 2
    assert out["summary"]["total_watch_seconds"] == 1200
    att = org_svc.audience_attendance(db, org, "30d")
    assert att["unique_attendees"] == 2
    assert att["avg_watch_minutes"] == 10.0


def test_an_event_with_no_record_at_all_stays_not_measured(db, org, ledger):
    make_event(db, org, "Quiet", start=_now() - timedelta(days=2))
    db.commit()
    out = org_svc.analytics(db, org, "30d")
    assert out["summary"]["watch_hours"] is None
    assert org_svc.audience_attendance(db, org, "30d")["avg_watch_minutes"] is None


# ── 4. HTTP: the two endpoints the reported screens read, against the test database ─────

class TestEndpoints:
    @pytest.fixture
    def client(self, monkeypatch):
        from starlette.testclient import TestClient
        import app.main as m
        from app.db import SessionLocal
        from app.models import AuditLog, User
        from app.security import create_access_token, hash_password

        state = {"sessions": {}, "summaries": {}}
        monkeypatch.setattr(bus, "session_get_all_sync",
                            lambda e: list(state["sessions"].get(str(e), [])))
        monkeypatch.setattr(bus, "summary_get_sync", lambda e: state["summaries"].get(str(e)))

        s = SessionLocal()
        made = {}
        try:
            o = Organization(name=f"PreLiveCo {uuid.uuid4().hex[:6]}", status="active")
            s.add(o)
            s.flush()
            made["org"] = o.id
            admin = User(org_id=o.id, full_name="PreLive Admin", role="org_admin",
                         is_active=True, email=f"pl-{uuid.uuid4().hex[:10]}@example.com",
                         username=f"pl{uuid.uuid4().hex[:10]}", password_hash=hash_password("x"),
                         email_verified=True)
            s.add(admin)
            s.flush()
            made["admin"] = admin.id
            ev = Event(org_id=o.id, created_by=admin.id, title="Q4 product launch",
                       status="scheduled", visibility="public", registration_required=True,
                       start_time=_now() - timedelta(days=2))
            s.add(ev)
            s.flush()
            made["event"] = ev.id
            pre_show_visit(s, state, ev)
            s.commit()
            c = TestClient(m.app)
            c.headers["Authorization"] = f"Bearer {create_access_token(admin, remember=False)}"
            yield c, ev
        finally:
            try:
                s.rollback()
                if made.get("event"):
                    for tbl in reversed(Base.metadata.sorted_tables):
                        for fk in tbl.foreign_keys:
                            if fk.column.table.name == "events" and tbl.name != "events":
                                s.execute(tbl.delete().where(fk.parent == made["event"]))
                    s.query(AnalyticsSnapshot).filter(
                        AnalyticsSnapshot.event_id == made["event"]).delete(
                        synchronize_session=False)
                    s.query(Event).filter(Event.id == made["event"]).delete(
                        synchronize_session=False)
                if made.get("org"):
                    s.query(AuditLog).filter(AuditLog.org_id == made["org"]).delete(
                        synchronize_session=False)
                if made.get("admin"):
                    s.query(User).filter(User.id == made["admin"]).delete(
                        synchronize_session=False)
                if made.get("org"):
                    s.query(Organization).filter(Organization.id == made["org"]).delete(
                        synchronize_session=False)
                s.commit()
            finally:
                s.close()

    def test_both_screens_read_zero_for_a_pre_show_visit(self, client):
        c, ev = client
        analytics = c.get("/api/organization/analytics", params={"range": "30d"}).json()
        row = next(r for r in analytics["reports"] if r["id"] == str(ev.id))
        assert row["total_watch_seconds"] == 0 and row["average_watch_seconds"] == 0
        assert analytics["summary"]["peak_viewers_summed"] == 0
        attendance = c.get("/api/organization/audience-attendance",
                           params={"range": "30d"}).json()
        assert attendance["unique_attendees"] == 0
        assert attendance["avg_watch_minutes"] == 0.0
