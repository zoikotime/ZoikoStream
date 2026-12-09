"""Organization -> Audience & access: a "Last N days" report ends NOW (bug report #7).

── THE BUG ─────────────────────────────────────────────────────────────────────────────
Viewed on 2026-12-05 with "Last 30 days" selected, the Audience & access page counted and
listed the "Q4 product launch" scheduled for 2026-12-24. Every Audience figure chose its
events with a LOWER bound only:

  * GET /events (the "Access by event" table and audience-access.csv) got a browser-computed
    `date_from` and nothing else: `start_time >= since`;
  * org.audience_summary (Events in scope, Registrations, capacity) and
    org.audience_attendance (show rate, returning viewers) used
    `start_time >= since OR end_time >= since OR ...`;
  * audience.insights' registration -> attendance used the same predicate.

A future event satisfies `start_time >= since` and `end_time >= since`, so its registrations
(which people make BEFORE an event) and the event itself were reported as history.

The window is [now - N days, now]. An event belongs to it once it has started (or overlaps
it), while it is on air, or when it was actually broadcast inside it; otherwise a
future-scheduled event is out. That is one predicate, `crud.event.reporting_window_clause`,
over one window, `org.reporting_window`, used by every Audience figure and the table.

Audience-specific semantics checked here rather than assumed from bug #6:
  * registrations are counted by their EVENT's occurrence, not by when someone registered,
    so a future event's early sign-ups are excluded while a past event's are all kept;
  * viewer sessions and blocked join attempts are records of something that HAPPENED at a
    stated time and stay windowed by their own timestamps (see the last section).

── HOW ─────────────────────────────────────────────────────────────────────────────────
Same SQLite harness as test_org_analytics_window.py (real schema, real SQL, bus silenced),
with the reporting clock pinned to the report's own "current date". The HTTP section at the
end runs the real endpoints against the test database with relative times.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker


@compiles(PGUUID, "sqlite")
def _pg_uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


from app.crud import event as event_crud
from app.db import Base
import app.models  # noqa: F401  — registers every table on Base.metadata
from app.models.audience import AudienceSession, JoinDenial
from app.models.event import Event, EventRegistration
from app.models.live import BroadcastSession
from app.models.organization import Organization
from app.services import audience as audience_svc
from app.services import org as org_svc

UTC = timezone.utc

# The report's "current date" (2026-12-05), at 20:00 UTC — already 01:30 on 2026-12-06 in
# the organization's zone (IST), so "today" differs between the two zones.
NOW = datetime(2026, 12, 5, 20, 0, tzinfo=UTC)
SINCE_30D = NOW - timedelta(days=30)
RANGES = ["7d", "30d", "90d", "12m"]


# ── fixtures ────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'audience_window.sqlite'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    from app.services import bus
    monkeypatch.setattr(bus, "summary_get_sync", lambda _e: None)
    monkeypatch.setattr(bus, "session_get_all_sync", lambda _e: [])
    # Both services' clocks, so the test does not depend on which one a figure reads.
    monkeypatch.setattr(org_svc, "_now", lambda: NOW)
    monkeypatch.setattr(audience_svc, "_now", lambda: NOW)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def org(db):
    row = Organization(id=uuid.uuid4(), name="Acme", slug=f"acme-{uuid.uuid4().hex[:6]}",
                       timezone="Asia/Kolkata")
    db.add(row)
    db.commit()
    return row


def make_event(db, org, title, start, *, status="ended", duration=timedelta(hours=1),
               visibility="public", required=False, limit=None, created=None):
    ev = Event(id=uuid.uuid4(), org_id=org.id, created_by=uuid.uuid4(), title=title,
               start_time=start, end_time=start + duration if (start and duration) else None,
               status=status, visibility=visibility, registration_required=required,
               registration_limit=limit, created_at=created or NOW - timedelta(days=60))
    db.add(ev)
    return ev


def register(db, ev, email=None, *, claimed=None, created=None):
    reg = EventRegistration(id=uuid.uuid4(), event_id=ev.id, name="Guest",
                            email=email or f"g-{uuid.uuid4().hex[:8]}@example.com",
                            claimed_at=claimed, created_at=created or NOW - timedelta(days=3))
    db.add(reg)
    return reg


def broadcast(db, ev, started):
    db.add(BroadcastSession(id=uuid.uuid4(), event_id=ev.id, org_id=ev.org_id, status="ended",
                            started_at=started, ended_at=started + timedelta(minutes=30),
                            peak_viewers=0, ended_reason="host", settings={}))


def summary(db, org, range_key="30d"):
    return org_svc.audience_summary(db, org, range_key=range_key)


def attendance(db, org, range_key="30d"):
    return org_svc.audience_attendance(db, org, range_key=range_key)


def insights(db, org, range_key="30d"):
    return audience_svc.insights(db, org, range_key=range_key)


def table(db, org, range_key="30d"):
    """The Access-by-event table exactly as GET /events?range= builds it."""
    items, total = event_crud.list_events(db, org.id, window=org_svc.reporting_window(range_key),
                                          sort_by="start_time", order="desc", page_size=100)
    assert total == len(items)
    return sorted(e.title for e in items)


def in_report(db, org, range_key="30d"):
    """The titles every Audience figure agrees are in the window."""
    return table(db, org, range_key)


# ── the reported scenario ───────────────────────────────────────────────────────────────

@pytest.fixture
def reported(db, org):
    """The PDF's case: a webinar held in November, and the Q4 product launch scheduled for
    2026-12-24 whose invitees registered (one already opened their invitation) this week."""
    held = datetime(2026, 11, 20, 5, 30, tzinfo=UTC)
    webinar = make_event(db, org, "November webinar", held, visibility="private",
                         required=True, limit=3)
    broadcast(db, webinar, held)
    register(db, webinar, "asha@example.com", claimed=held, created=held - timedelta(days=5))
    register(db, webinar, "ben@example.com", claimed=held, created=held - timedelta(days=5))
    register(db, webinar, "chen@example.com", created=held - timedelta(days=5))

    launch = make_event(db, org, "Q4 product launch", datetime(2026, 12, 24, 5, 30, tzinfo=UTC),
                        status="scheduled", duration=timedelta(hours=4), visibility="private",
                        required=True, limit=2, created=NOW - timedelta(days=4))
    # Asha opened her launch invitation already: claimed_at is set pre-live.
    register(db, launch, "asha@example.com", claimed=NOW - timedelta(days=1),
             created=NOW - timedelta(days=2))
    register(db, launch, "dev@example.com", created=NOW - timedelta(days=2))
    db.commit()
    return webinar, launch


def test_the_future_event_is_not_in_the_access_table_or_its_csv(db, org, reported):
    # audience-access.csv is built from exactly these rows.
    assert table(db, org) == ["November webinar"]


def test_the_future_event_is_not_in_the_summary_counters(db, org, reported):
    s = summary(db, org)
    assert s["events"] == 1
    assert s["registration_required"] == 1
    assert s["registrations"] == 3, "the launch's two early sign-ups are not 30-day history"
    assert s["events_with_capacity"] == 1
    assert s["at_capacity"] == 1, "the launch is full, but it has not happened"


def test_the_future_event_is_not_in_attendance(db, org, reported):
    a = attendance(db, org)
    # Only the webinar's private invitations: 2 of 3 claimed.
    assert a["show_rate"] == 67
    # Asha's launch invitation does not make her a returning viewer yet.
    assert a["returning"] == 0


def test_the_future_event_is_not_in_registration_to_attendance(db, org, reported):
    ra = insights(db, org)["registration_attendance"]
    assert ra["registered"] == 3
    assert ra["applicable"] is True


def test_the_page_agrees_with_itself(db, org, reported):
    """Table, KPI row, attendance and insights describe ONE set of events."""
    s, ra = summary(db, org), insights(db, org)["registration_attendance"]
    assert len(table(db, org)) == s["events"]
    assert ra["registered"] == s["registrations"]


@pytest.mark.parametrize("range_key", RANGES)
def test_a_future_event_is_excluded_from_every_range(db, org, range_key):
    nxt = make_event(db, org, "Next month", NOW + timedelta(days=20), status="scheduled",
                     required=True, limit=1)
    register(db, nxt)
    tomorrow = make_event(db, org, "Tomorrow", NOW + timedelta(days=1), status="published")
    register(db, tomorrow)
    db.commit()
    assert table(db, org, range_key) == []
    s = summary(db, org, range_key)
    assert (s["events"], s["registrations"], s["at_capacity"]) == (0, 0, 0)
    assert insights(db, org, range_key)["registration_attendance"]["registered"] == 0
    assert attendance(db, org, range_key)["show_rate"] is None


# ── historical records are kept ─────────────────────────────────────────────────────────

def test_an_event_inside_the_window_is_included_with_all_its_registrations(db, org):
    ev = make_event(db, org, "Last week", NOW - timedelta(days=7))
    # Sign-ups made BEFORE the window opened still belong to an event held inside it.
    register(db, ev, created=NOW - timedelta(days=45))
    register(db, ev, created=NOW - timedelta(days=8))
    db.commit()
    assert in_report(db, org) == ["Last week"]
    assert summary(db, org)["registrations"] == 2
    assert insights(db, org)["registration_attendance"]["registered"] == 2


def test_an_event_older_than_the_window_is_excluded(db, org):
    ev = make_event(db, org, "Two months ago", NOW - timedelta(days=60))
    register(db, ev, created=NOW - timedelta(days=2))
    db.commit()
    assert in_report(db, org) == []
    assert summary(db, org)["registrations"] == 0


@pytest.mark.parametrize("range_key, days", [("7d", 7), ("30d", 30), ("90d", 90)])
def test_the_range_key_moves_the_window(db, org, range_key, days):
    make_event(db, org, "Just inside", NOW - timedelta(days=days) + timedelta(hours=1))
    make_event(db, org, "Just outside", NOW - timedelta(days=days) - timedelta(hours=2),
               duration=timedelta(minutes=30))
    db.commit()
    assert in_report(db, org, range_key) == ["Just inside"]
    assert summary(db, org, range_key)["events"] == 1


# ── exact boundaries ────────────────────────────────────────────────────────────────────

def test_the_window_start_is_inclusive(db, org):
    make_event(db, org, "At since", SINCE_30D, duration=None)
    db.commit()
    assert in_report(db, org) == ["At since"]
    assert summary(db, org)["events"] == 1


def test_the_window_end_is_now_inclusive(db, org):
    make_event(db, org, "Starts now", NOW, status="published")
    make_event(db, org, "Starts in a second", NOW + timedelta(seconds=1), status="published")
    db.commit()
    assert in_report(db, org) == ["Starts now"]
    assert summary(db, org)["events"] == 1


def test_an_event_that_ended_just_before_the_window_is_excluded(db, org):
    make_event(db, org, "Ended before", SINCE_30D - timedelta(hours=2),
               duration=timedelta(hours=1, minutes=59))
    db.commit()
    assert in_report(db, org) == []


def test_an_event_overlapping_the_window_start_still_counts(db, org):
    make_event(db, org, "Overlaps since", SINCE_30D - timedelta(hours=1),
               duration=timedelta(hours=3))
    db.commit()
    assert in_report(db, org) == ["Overlaps since"]


def test_todays_events_count_once_they_have_started(db, org):
    make_event(db, org, "This morning", NOW - timedelta(hours=6))
    make_event(db, org, "Tonight", NOW + timedelta(hours=3), status="published")
    db.commit()
    assert in_report(db, org) == ["This morning"]


# ── live and actually-started events ────────────────────────────────────────────────────

def test_an_event_in_progress_is_included(db, org):
    ev = make_event(db, org, "On air", NOW - timedelta(minutes=40), status="live",
                    duration=timedelta(hours=2))
    register(db, ev)
    db.commit()
    assert in_report(db, org) == ["On air"]
    assert summary(db, org)["registrations"] == 1


@pytest.mark.parametrize("status", ["live", "degraded"])
def test_an_event_on_air_ahead_of_its_schedule_is_included(db, org, status):
    make_event(db, org, "Early start", NOW + timedelta(hours=1), status=status)
    db.commit()
    assert in_report(db, org) == ["Early start"]
    assert summary(db, org)["events"] == 1


def test_an_event_broadcast_in_the_window_then_rescheduled_still_counts(db, org):
    """Its audience exists, so it is history even though its schedule now says next month."""
    ev = make_event(db, org, "Rescheduled", NOW + timedelta(days=30), status="scheduled")
    broadcast(db, ev, NOW - timedelta(days=3))
    register(db, ev)
    db.commit()
    assert in_report(db, org) == ["Rescheduled"]
    assert summary(db, org)["registrations"] == 1


def test_an_unscheduled_draft_created_in_the_window_is_kept_as_before(db, org):
    make_event(db, org, "Draft", None, status="draft", created=NOW - timedelta(days=2))
    make_event(db, org, "Old draft", None, status="draft", created=NOW - timedelta(days=50))
    db.commit()
    assert summary(db, org)["events"] == 1
    assert in_report(db, org) == ["Draft"]


# ── organization timezone and date boundaries ───────────────────────────────────────────

def test_the_boundary_is_an_instant_not_a_local_calendar_day(db, org):
    """NOW is 01:30 on 6 Dec in the organization's zone (IST). An event at 02:30 IST on 6 Dec
    is "today" locally but has not started; one at 00:30 IST on 6 Dec has."""
    make_event(db, org, "00:30 IST", datetime(2026, 12, 5, 19, 0, tzinfo=UTC))
    make_event(db, org, "02:30 IST", datetime(2026, 12, 5, 21, 0, tzinfo=UTC), status="published")
    db.commit()
    assert in_report(db, org) == ["00:30 IST"]
    assert summary(db, org)["events"] == 1


def test_a_utc_organization_draws_the_same_line(db, org):
    org.timezone = "UTC"
    db.commit()
    make_event(db, org, "Past", NOW - timedelta(minutes=1))
    make_event(db, org, "Future", NOW + timedelta(minutes=1), status="published")
    db.commit()
    assert in_report(db, org) == ["Past"]


# ── activity records keep their own timestamps ──────────────────────────────────────────

def test_viewer_sessions_and_blocked_joins_are_windowed_by_when_they_happened(db, org):
    """These are records of something that occurred at a stated time, not of an event's
    schedule, so the fix does not change them: a refused attempt on a future event's watch
    page this week did happen this week. They are pinned here so a later change to the event
    predicate cannot silently move them too."""
    past = make_event(db, org, "Held", NOW - timedelta(days=2))
    future = make_event(db, org, "Upcoming", NOW + timedelta(days=10), status="scheduled",
                        visibility="private")
    db.add(AudienceSession(id=uuid.uuid4(), org_id=org.id, event_id=past.id, viewer_key="v" * 64,
                           device_type="desktop", browser="chrome", os="windows",
                           client_type="web", joined_at=NOW - timedelta(days=2),
                           last_seen_at=NOW - timedelta(days=2), join_count=1, watch_seconds=60))
    db.add(JoinDenial(id=uuid.uuid4(), org_id=org.id, event_id=future.id, reason="not_invited",
                      created_at=NOW - timedelta(days=1)))
    db.add(JoinDenial(id=uuid.uuid4(), org_id=org.id, event_id=past.id, reason="not_invited",
                      created_at=NOW - timedelta(days=40)))
    db.commit()
    out = insights(db, org)
    assert out["viewers"] == 1
    assert out["blocked_join_attempts"]["total"] == 1


# ── the window helper itself ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("range_key, span", [("7d", 7), ("30d", 30), ("90d", 90), ("12m", 365)])
def test_reporting_window_ends_now(db, range_key, span):
    since, until = org_svc.reporting_window(range_key)
    assert until == NOW
    assert since == NOW - timedelta(days=span)


def test_an_unknown_range_falls_back_to_30_days_as_before(db):
    assert org_svc.reporting_window("bogus") == (SINCE_30D, NOW)


# ── HTTP: the real endpoints against the test database ──────────────────────────────────

class TestEndpoints:
    """GET /events?range= and the three audience endpoints, end to end, with real time."""

    @pytest.fixture
    def world(self):
        from app.db import SessionLocal
        from app.models import User
        from app.security import create_access_token, hash_password
        from starlette.testclient import TestClient
        import app.main as m

        s = SessionLocal()
        made_events, made = [], {}
        try:
            org_row = Organization(name=f"AudWindow {uuid.uuid4().hex[:6]}", status="active")
            s.add(org_row)
            s.flush()
            made["org"] = org_row.id
            admin = User(org_id=org_row.id, full_name="Window Admin", role="org_admin",
                         is_active=True, email=f"aw-{uuid.uuid4().hex[:10]}@example.com",
                         username=f"aw{uuid.uuid4().hex[:10]}", password_hash=hash_password("x"),
                         email_verified=True)
            s.add(admin)
            s.flush()
            made["admin"] = admin.id
            now = datetime.now(UTC)
            for title, start, status_ in (("Held", now - timedelta(days=5), "ended"),
                                          ("Future launch", now + timedelta(days=19), "scheduled")):
                ev = Event(org_id=org_row.id, created_by=admin.id, title=title, status=status_,
                           visibility="private", registration_required=True,
                           registration_limit=1, start_time=start,
                           end_time=start + timedelta(hours=4))
                s.add(ev)
                s.flush()
                s.add(EventRegistration(event_id=ev.id, name="Guest",
                                        email=f"g-{uuid.uuid4().hex[:8]}@example.com"))
                made_events.append(ev.id)
            s.commit()
            client = TestClient(m.app)
            client.headers["Authorization"] = f"Bearer {create_access_token(admin, remember=False)}"
            yield client
        finally:
            # Same cleanup as test_audience_insights.World: every row that points at the
            # events, then the events, the admin and the organization.
            from app.models import AuditLog, User
            try:
                s.rollback()
                if made_events:
                    for tbl in reversed(Base.metadata.sorted_tables):
                        for fk in tbl.foreign_keys:
                            if fk.column.table.name == "events" and tbl.name != "events":
                                s.execute(tbl.delete().where(fk.parent.in_(made_events)))
                    s.query(Event).filter(Event.id.in_(made_events)).delete(synchronize_session=False)
                if made.get("org"):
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

    @pytest.mark.parametrize("range_key", ["7d", "30d", "90d"])
    def test_every_audience_endpoint_excludes_the_future_event(self, world, range_key):
        listed = world.get("/api/events", params={"range": range_key, "page_size": 100,
                                                  "sort_by": "start_time"})
        assert listed.status_code == 200, listed.text
        titles = [e["title"] for e in listed.json()["items"]]
        assert "Future launch" not in titles
        assert titles == ["Held"]
        assert listed.json()["total"] == 1

        s = world.get("/api/organization/audience-summary", params={"range": range_key}).json()
        assert (s["events"], s["registrations"], s["at_capacity"]) == (1, 1, 1)
        ins = world.get("/api/organization/audience-insights", params={"range": range_key}).json()
        assert ins["registration_attendance"]["registered"] == 1
        att = world.get("/api/organization/audience-attendance", params={"range": range_key})
        assert att.status_code == 200, att.text

    def test_without_range_the_events_list_is_unchanged(self, world):
        """The Events page and every other caller send no range: they still see upcoming
        events (it is only the Audience report window that ends now)."""
        titles = [e["title"] for e in world.get("/api/events", params={"page_size": 100}).json()["items"]]
        assert sorted(titles) == ["Future launch", "Held"]

    def test_an_unknown_range_is_refused_not_ignored(self, world):
        assert world.get("/api/events", params={"range": "1y"}).status_code == 422
