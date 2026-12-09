"""Organization -> Analytics -> Overview: a "Last N days" window ends NOW (bug report #6).

── THE BUG ─────────────────────────────────────────────────────────────────────────────
`org.analytics()` chose the window's events with a lower bound only (`start_time >= since`,
`end_time >= since`). An event SCHEDULED for the future satisfies both, so the report's
"Q4 product launch" (scheduled 2026-12-24, viewed on 2026-12-05) appeared under "Last 30
days": in the event count, the reports table, the chart's buckets and the exported
zoikostream-analytics-30d.csv, which is built from exactly those report rows.

The window is [now - N days, now]. A scheduled event belongs to it once it has started;
an event on air, or one actually broadcast inside the window, belongs to it whatever its
schedule says. Everything else about the aggregation is unchanged, and the last test
proves the totals are exactly what the in-window events alone produce.

── HOW ─────────────────────────────────────────────────────────────────────────────────
Same SQLite harness as test_org_analytics_sessions.py (real schema, real SQL, no shared
database, bus silenced). The service's clock is pinned to the report's own "current
date", so every boundary below is exact rather than "a few seconds either side".
"""
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker


@compiles(PGUUID, "sqlite")
def _pg_uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


from app.db import Base
import app.models  # noqa: F401  — registers every table on Base.metadata
from app.models.event import Event
from app.models.live import AnalyticsSnapshot, BroadcastSession
from app.models.organization import Organization
from app.services import org as org_svc

UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")

# The report's "current date" (2026-12-05), at 20:00 UTC — which is already 01:30 on
# 2026-12-06 in the organization's zone (IST), so "today" differs between the two zones.
NOW = datetime(2026, 12, 5, 20, 0, tzinfo=UTC)
SINCE_30D = NOW - timedelta(days=30)


# ── fixtures ────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'analytics_window.sqlite'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    from app.services import bus
    monkeypatch.setattr(bus, "summary_get_sync", lambda _e: None)
    monkeypatch.setattr(bus, "session_get_all_sync", lambda _e: [])
    monkeypatch.setattr(org_svc, "_now", lambda: NOW)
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


def make_event(db, org, title, start, *, status="ended", duration=timedelta(minutes=30)):
    ev = Event(id=uuid.uuid4(), org_id=org.id, created_by=uuid.uuid4(), title=title,
               start_time=start, end_time=start + duration if duration else None,
               status=status, created_at=NOW - timedelta(days=60))
    db.add(ev)
    return ev


def make_session(db, ev, started, peak=0, duration=timedelta(minutes=30), status="ended"):
    db.add(BroadcastSession(
        id=uuid.uuid4(), event_id=ev.id, org_id=ev.org_id, status=status,
        started_at=started, ended_at=started + duration if status == "ended" else None,
        peak_viewers=peak, ended_reason="host" if status == "ended" else None, settings={}))


def make_snapshots(db, ev, count, viewers, started, messages=0):
    for i in range(count):
        db.add(AnalyticsSnapshot(
            id=uuid.uuid4(), event_id=ev.id, org_id=ev.org_id, viewers=viewers,
            participants=viewers + 1, on_stage=1, messages=messages, questions=0,
            reactions=0, hands=0, created_at=started + timedelta(seconds=15 * i)))


def run(db, org, range_key="30d"):
    return org_svc.analytics(db, org, range_key=range_key)


def titles(out):
    return sorted(r["event"] for r in out["reports"])


# ── the reported scenario ───────────────────────────────────────────────────────────────

def test_the_reported_future_event_is_not_in_last_30_days(db, org):
    """Viewed 2026-12-05: a webinar held 2026-11-20 is in; the Q4 product launch scheduled
    for 2026-12-24 is not — not in the rows, the count, the chart or the top events."""
    held = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    webinar = make_event(db, org, "November webinar", held)
    make_session(db, webinar, held, peak=4)
    make_snapshots(db, webinar, 8, 4, held)
    make_event(db, org, "Q4 product launch", datetime(2026, 12, 24, 5, 30, tzinfo=UTC),
               status="scheduled", duration=timedelta(hours=4))
    db.commit()

    out = run(db, org)
    assert titles(out) == ["November webinar"]
    # The exported CSV is one row per report: the future event cannot be in it.
    assert all(r["date"] <= "2026-12-06" for r in out["reports"])
    assert "Q4 product launch" not in [t["label"] for t in out["top_events"]]
    labels = [p["label"] for p in out["trends"]["viewership"]]
    assert "Dec 24" not in labels, "no chart bucket may be invented for a future event"
    assert labels[-1] == "Dec 06", "the timeline ends at today in the organization's zone"


@pytest.mark.parametrize("range_key", ["7d", "30d", "90d", "12m"])
def test_a_future_event_is_excluded_from_every_range(db, org, range_key):
    make_event(db, org, "Next month", NOW + timedelta(days=20), status="scheduled")
    make_event(db, org, "Tomorrow", NOW + timedelta(days=1), status="published")
    db.commit()
    assert titles(run(db, org, range_key)) == []


# ── window boundaries ───────────────────────────────────────────────────────────────────

def test_an_event_inside_the_last_30_days_is_included(db, org):
    make_event(db, org, "Last week", NOW - timedelta(days=7))
    db.commit()
    assert titles(run(db, org)) == ["Last week"]


def test_an_event_older_than_30_days_is_excluded(db, org):
    make_event(db, org, "Six weeks ago", NOW - timedelta(days=42))
    db.commit()
    assert titles(run(db, org)) == []


def test_the_window_start_is_inclusive(db, org):
    make_event(db, org, "Exactly 30 days ago", SINCE_30D, duration=timedelta(minutes=1))
    db.commit()
    assert titles(run(db, org)) == ["Exactly 30 days ago"]


def test_an_event_that_ended_just_before_the_window_is_excluded(db, org):
    make_event(db, org, "Ended a second too early", SINCE_30D - timedelta(hours=1),
               duration=timedelta(hours=1) - timedelta(seconds=1))
    db.commit()
    assert titles(run(db, org)) == []


def test_an_event_overlapping_the_window_start_still_counts(db, org):
    """Unchanged: started before the window, ran into it."""
    make_event(db, org, "Overlaps the start", SINCE_30D - timedelta(hours=1),
               duration=timedelta(hours=2))
    db.commit()
    assert titles(run(db, org)) == ["Overlaps the start"]


def test_the_window_end_is_now_inclusive(db, org):
    make_event(db, org, "Starting this instant", NOW, status="scheduled")
    make_event(db, org, "Starting in one second", NOW + timedelta(seconds=1), status="scheduled")
    db.commit()
    assert titles(run(db, org)) == ["Starting this instant"]


# ── today ───────────────────────────────────────────────────────────────────────────────

def test_todays_events_count_once_they_have_started(db, org):
    make_event(db, org, "This morning", NOW - timedelta(hours=8))
    make_event(db, org, "Later today", NOW + timedelta(hours=2), status="scheduled")
    db.commit()
    assert titles(run(db, org)) == ["This morning"]


def test_an_event_in_progress_is_included(db, org):
    """Started ten minutes ago, scheduled to end in fifty: it overlaps the window."""
    started = NOW - timedelta(minutes=10)
    ev = make_event(db, org, "On air now", started, status="live", duration=timedelta(hours=1))
    make_session(db, ev, started, status="live")
    db.commit()
    assert titles(run(db, org)) == ["On air now"]


def test_an_event_on_air_ahead_of_its_schedule_is_included(db, org):
    """Unchanged: the host went live early. It is happening now, whatever the schedule."""
    ev = make_event(db, org, "Went live early", NOW + timedelta(minutes=30), status="live")
    make_session(db, ev, NOW - timedelta(minutes=5), status="live")
    db.commit()
    assert titles(run(db, org)) == ["Went live early"]


def test_an_event_broadcast_in_the_window_then_rescheduled_still_counts(db, org):
    """Unchanged: a broadcast that really happened in the window is reported, dated by
    that broadcast, even though the event now carries a future schedule."""
    aired = NOW - timedelta(days=3)
    ev = make_event(db, org, "Aired, then rescheduled", NOW + timedelta(days=10),
                    status="scheduled")
    make_session(db, ev, aired, peak=3)
    db.commit()
    out = run(db, org)
    assert titles(out) == ["Aired, then rescheduled"]
    assert out["reports"][0]["date"] == aired.astimezone(IST).date().isoformat()


# ── timezones ───────────────────────────────────────────────────────────────────────────

def test_the_boundary_is_an_instant_not_a_local_calendar_day(db, org):
    """NOW is 2026-12-05 20:00 UTC = 2026-12-06 01:30 IST. Two events share the IST date
    2026-12-06: one started 60 minutes ago, one starts in 60 minutes. Only the first has
    happened, and sharing the organization's "today" must not pull the second in."""
    make_event(db, org, "00:30 IST, already held", NOW - timedelta(hours=1))
    make_event(db, org, "02:30 IST, not yet", NOW + timedelta(hours=1), status="scheduled")
    db.commit()
    out = run(db, org)
    assert titles(out) == ["00:30 IST, already held"]
    assert out["reports"][0]["date"] == "2026-12-06", "dated in the organization's zone"


def test_a_utc_organization_draws_the_same_line(db, org):
    org.timezone = None
    make_event(db, org, "Held", NOW - timedelta(hours=1))
    make_event(db, org, "Not yet", NOW + timedelta(hours=1), status="scheduled")
    db.commit()
    out = run(db, org)
    assert out["timezone"] == "UTC"
    assert titles(out) == ["Held"]
    assert out["reports"][0]["date"] == "2026-12-05"


# ── the analytics themselves are unchanged ──────────────────────────────────────────────

def test_totals_are_exactly_the_in_window_events_totals(db, org):
    """A future event carrying recorded samples (pre-live, say) must add nothing, and the
    in-window event's figures must be what they always were: 8 ticks x 11 viewers x 15 s,
    peak 11, one message seen on every tick counted once."""
    held = NOW - timedelta(days=3)
    ev = make_event(db, org, "Held", held)
    make_session(db, ev, held, peak=11)
    make_snapshots(db, ev, 8, 11, held, messages=1)

    upcoming = make_event(db, org, "Upcoming", NOW + timedelta(days=19), status="scheduled")
    make_snapshots(db, upcoming, 40, 7, NOW - timedelta(hours=2), messages=5)
    db.commit()

    out = run(db, org)
    assert titles(out) == ["Held"]
    s = out["summary"]
    assert s["peak"] == 11
    assert s["peak_viewers_summed"] == 11
    assert s["watch_hours"] == pytest.approx(8 * 11 * 15 / 3600, abs=1e-3)
    report = out["reports"][0]
    assert report["viewers"] == 11
    assert report["chat_count"] == 1
    assert report["date"] == held.astimezone(IST).date().isoformat()
