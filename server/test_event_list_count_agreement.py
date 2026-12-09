"""Organization -> Events -> All events: the count and the list describe the same events (#14).

── THE BUG ─────────────────────────────────────────────────────────────────────────────
The "All events" card read 05 ("Including drafts and completed") while the list below read
"Showing 1-3 of 3 events".

The list was right. The card summed EVERY key of GET /events/status-counts'
`display_counts` except `archived` - and `display_counts` carries, besides one bucket per
status, the derived `upcoming` bucket: an aggregate of every pre-live status that is already
counted under its own status (published, scheduled, ready_to_arm, armed). Each upcoming event
was therefore counted twice. Three events, two of them upcoming: 3 + 2 = 5.

── THE FIX ─────────────────────────────────────────────────────────────────────────────
status-counts now also returns `total`: the number of events GET /events lists with no
filter (every non-deleted event except archived - list_events' own default), computed by
crud.event.listed_total from the canonical per-status counts, never from derived buckets.
The card and the All tab show that number. Nothing is hidden from the list to make the
numbers agree.

These pin, against real SQL, that `total` equals the unfiltered list's total across every
status - draft, missed, cancelled, live, ended, archived and deleted included - and that each
status tab's count equals the list that tab requests, page by page.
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


from app.crud import event as crud
from app.db import Base
import app.models  # noqa: F401  — registers every table on Base.metadata
from app.models.event import Event
from app.models.live import BroadcastSession
from app.models.organization import Organization

UTC = timezone.utc
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'events_count.sqlite'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def org(db):
    row = Organization(id=uuid.uuid4(), name="Acme", slug=f"acme-{uuid.uuid4().hex[:6]}")
    db.add(row)
    db.commit()
    return row


def make(db, org, title, status, start=None, *, deleted=False):
    ev = Event(id=uuid.uuid4(), org_id=org.id, created_by=uuid.uuid4(), title=title,
               status=status, start_time=start, created_at=NOW - timedelta(days=10),
               deleted_at=NOW - timedelta(days=1) if deleted else None)
    db.add(ev)
    return ev


def listed(db, org, **kw):
    kw.setdefault("page_size", 100)
    items, total = crud.list_events(db, org.id, now=NOW, **kw)
    return [e.title for e in items], total


def counts(db, org):
    canonical = crud.status_counts(db, org.id)
    display = crud.display_status_counts(db, org.id, now=NOW)
    return canonical, display, crud.listed_total(canonical)


# ── the reported shape ──────────────────────────────────────────────────────────────────

@pytest.fixture
def reported(db, org):
    """Three events, two of them upcoming - exactly the shape that read 05 over 3 rows."""
    make(db, org, "Q4 product launch", "scheduled", NOW + timedelta(days=19))
    make(db, org, "Year-end webinar", "published", NOW + timedelta(days=25))
    make(db, org, "November town hall", "ended", NOW - timedelta(days=20))
    db.commit()


def test_the_total_is_the_number_of_events_the_list_shows(db, org, reported):
    canonical, display, total = counts(db, org)
    titles, list_total = listed(db, org)
    assert total == list_total == len(titles) == 3


def test_summing_every_display_bucket_is_the_double_count_that_read_05(db, org, reported):
    """Pins the trap so the card can never be built that way again: `upcoming` is an
    aggregate of buckets already present, so summing all keys counts upcoming events twice."""
    canonical, display, total = counts(db, org)
    naive = sum(n for k, n in display.items() if k != "archived")
    assert display["upcoming"] == 2
    assert naive == 5 == total + display["upcoming"]


# ── every status, archived and deleted included ─────────────────────────────────────────

@pytest.fixture
def every_status(db, org):
    make(db, org, "Draft", "draft")
    make(db, org, "Published", "published", NOW + timedelta(days=3))
    make(db, org, "Scheduled", "scheduled", NOW + timedelta(days=4))
    make(db, org, "Missed", "scheduled", NOW - timedelta(days=2))      # overdue, never aired
    make(db, org, "Ready", "ready_to_arm", NOW + timedelta(hours=2))
    make(db, org, "Armed", "armed", NOW + timedelta(minutes=20))
    make(db, org, "Live", "live", NOW - timedelta(minutes=30))
    make(db, org, "Degraded", "degraded", NOW - timedelta(minutes=10))
    make(db, org, "Ended", "ended", NOW - timedelta(days=5))
    make(db, org, "Cancelled", "cancelled", NOW + timedelta(days=6))
    make(db, org, "Archived", "archived", NOW - timedelta(days=60))
    make(db, org, "Deleted", "ended", NOW - timedelta(days=7), deleted=True)
    db.commit()


def test_all_counts_exactly_the_unfiltered_list(db, org, every_status):
    canonical, display, total = counts(db, org)
    titles, list_total = listed(db, org)
    assert total == list_total == 10
    assert "Archived" not in titles and "Deleted" not in titles
    # Drafts, missed, cancelled and completed events are all IN the list and the count.
    for title in ("Draft", "Missed", "Cancelled", "Ended"):
        assert title in titles


def test_archived_events_are_reachable_but_not_in_all(db, org, every_status):
    canonical, _, total = counts(db, org)
    titles, n = listed(db, org, status="archived")
    assert titles == ["Archived"] and n == canonical["archived"] == 1
    assert total == sum(canonical.values()) - canonical["archived"]


def test_deleted_events_are_in_no_count_and_no_list(db, org, every_status):
    canonical, display, total = counts(db, org)
    assert sum(canonical.values()) == 11          # 12 created, one deleted
    assert all("Deleted" not in listed(db, org, status=s)[0] for s in canonical)


@pytest.mark.parametrize("tab, keys", [
    ("upcoming", ("upcoming",)),
    ("on_air", ("live", "degraded")),
    ("ended", ("ended",)),
    ("draft", ("draft",)),
    ("missed", ("missed",)),
    ("cancelled", ("cancelled",)),
])
def test_each_status_tab_count_equals_the_list_it_requests(db, org, every_status, tab, keys):
    _, display, _ = counts(db, org)
    _, n = listed(db, org, display_status=tab)
    assert n == sum(display[k] for k in keys)


# ── pagination: the total is every match, the page is a slice ───────────────────────────

def test_pagination_distinguishes_the_total_from_the_page(db, org, every_status):
    _, _, total = counts(db, org)
    seen = []
    for page in (1, 2, 3, 4):
        items, n = crud.list_events(db, org.id, page=page, page_size=3, now=NOW,
                                    sort_by="title", order="asc")
        assert n == total == 10, "every page reports ALL matching events"
        seen += [e.title for e in items]
    assert len(seen) == len(set(seen)) == 10, "no event is skipped or repeated across pages"


# ── filters narrow the list, never the card's total ─────────────────────────────────────

def test_a_search_or_date_filter_narrows_the_list_and_leaves_the_total(db, org, every_status):
    _, _, total = counts(db, org)
    _, by_search = listed(db, org, q="sched")
    _, by_date = listed(db, org, date_from=NOW, date_to=NOW + timedelta(days=7))
    assert by_search < total and by_date < total
    assert total == 10


def test_an_event_that_aired_is_not_missed(db, org):
    """The derived Missed bucket is split out of Scheduled, not added to it."""
    ev = make(db, org, "Aired late", "scheduled", NOW - timedelta(days=2))
    db.add(BroadcastSession(id=uuid.uuid4(), event_id=ev.id, org_id=org.id, status="ended",
                            started_at=NOW - timedelta(days=2), peak_viewers=0, settings={}))
    db.commit()
    canonical, display, total = counts(db, org)
    assert display["missed"] == 0 and display["scheduled"] == 1
    assert total == listed(db, org)[1] == 1


# ── HTTP: the endpoint the card reads, against the test database ────────────────────────

class TestEndpoint:
    @pytest.fixture
    def client(self):
        from starlette.testclient import TestClient
        import app.main as m
        from app.db import SessionLocal
        from app.models import AuditLog, User
        from app.security import create_access_token, hash_password

        s = SessionLocal()
        made = {}
        try:
            o = Organization(name=f"CountCo {uuid.uuid4().hex[:6]}", status="active")
            s.add(o)
            s.flush()
            made["org"] = o.id
            admin = User(org_id=o.id, full_name="Count Admin", role="org_admin", is_active=True,
                         email=f"cc-{uuid.uuid4().hex[:10]}@example.com",
                         username=f"cc{uuid.uuid4().hex[:10]}", password_hash=hash_password("x"),
                         email_verified=True)
            s.add(admin)
            s.flush()
            made["admin"] = admin.id
            now = datetime.now(UTC)
            for title, status_, start in (
                    ("Launch", "scheduled", now + timedelta(days=19)),
                    ("Webinar", "published", now + timedelta(days=25)),
                    ("Town hall", "ended", now - timedelta(days=20)),
                    ("Old", "archived", now - timedelta(days=90))):
                s.add(Event(org_id=o.id, created_by=admin.id, title=title, status=status_,
                            start_time=start))
            s.commit()
            c = TestClient(m.app)
            c.headers["Authorization"] = f"Bearer {create_access_token(admin, remember=False)}"
            yield c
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

    def test_the_card_total_matches_the_unfiltered_list(self, client):
        body = client.get("/api/events/status-counts").json()
        listed_ = client.get("/api/events", params={"page_size": 100}).json()
        assert body["total"] == listed_["total"] == 3
        assert body["display_counts"]["upcoming"] == 2
        # The old card arithmetic, for the record: 5.
        assert sum(n for k, n in body["display_counts"].items() if k != "archived") == 5

    def test_pagination_keeps_the_total(self, client):
        page = client.get("/api/events", params={"page_size": 2, "page": 2}).json()
        assert page["total"] == 3 and len(page["items"]) == 1
