"""DB access + validation helpers for the Events API. Pure queries and partial updates,
no HTTP. Mirrors crud/organization.py."""

import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, asc, case, desc, exists, func, or_, select

from ..config import settings
from ..models import (
    BroadcastSession, ContributorSession, Event, EventAccessLink, EventAssignment, EventFeedback,
    EventRegistration, LiveIngressEndpoint, LiveRecording, User,
)
from ..models.event import ARCHIVABLE_STATUSES, EVENT_STATUSES, ON_AIR_STATUSES, PRE_LIVE_STATUSES

# ── derived display status: "missed" ─────────────────────────────────────────────────────
#
# A Scheduled event whose start time has passed (plus a grace period) and that never went
# live is shown as MISSED. It is a DISPLAY state, never stored: the canonical status stays
# "scheduled", so every lifecycle action still applies — reschedule, cancel, archive, or go
# live late. This is the one definition; the Events list, its filter and its counters all
# read it from here, and the console shows what the API returns rather than re-deriving it.
#
# "Never went live" is decided from the broadcast record, not from the status alone: a
# BroadcastSession with a real started_at is the platform's own evidence that the event
# was on air.
DISPLAY_MISSED = "missed"
# The Events page's "Live now" filter: every event on air, degraded included — a degraded
# broadcast is still live to its viewers. A filter, never a status anything is set to.
DISPLAY_ON_AIR = "on_air"
# The Events page's "Upcoming" tab: everything before go-live that is not a draft, and not a
# Scheduled event whose start has already been missed.
DISPLAY_UPCOMING = "upcoming"
UPCOMING_STATUSES = ("published", "scheduled", "ready_to_arm", "armed")
DISPLAY_STATUSES = EVENT_STATUSES + (DISPLAY_MISSED,)
# Which canonical statuses can become Missed. Only "scheduled": a draft's time is tentative,
# and published / ready_to_arm / armed keep their own label (with a "start time passed" note).
MISSED_FROM_STATUSES = ("scheduled",)
# Pre-live statuses whose start time can be overdue at all (a draft's never is).
_OVERDUE_FROM_STATUSES = tuple(s for s in PRE_LIVE_STATUSES if s != "draft")


def start_grace() -> timedelta:
    return timedelta(minutes=max(0, int(settings.EVENT_START_GRACE_MINUTES)))


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _ever_broadcast():
    return exists(select(BroadcastSession.id).where(
        BroadcastSession.event_id == Event.id, BroadcastSession.started_at.isnot(None)))


def overdue_clause(now: datetime | None = None):
    """SQL: the event is overdue at `now` (UTC) past start + grace without having broadcast."""
    cutoff = (now or datetime.now(timezone.utc)) - start_grace()
    return and_(Event.status.in_(_OVERDUE_FROM_STATUSES), Event.start_time.isnot(None),
                Event.start_time < cutoff, ~_ever_broadcast())


def missed_clause(now: datetime | None = None):
    """SQL: the event is Missed at `now` (UTC)."""
    cutoff = (now or datetime.now(timezone.utc)) - start_grace()
    return and_(Event.status.in_(MISSED_FROM_STATUSES), Event.start_time.isnot(None),
                Event.start_time < cutoff, ~_ever_broadcast())


def reporting_window_clause(since: datetime, until: datetime):
    """SQL: the event belongs to a "Last N days" report window [since, until].

    `until` is NOW, never open-ended. An event is in the window when it started inside it,
    when it was running across the window's start, while it is on air (whatever its schedule
    says), when it was actually broadcast inside it, or - an unscheduled draft - when it was
    created inside it. A future-scheduled event that has not started is none of these, so it
    is not reported as history (bug reports #6 and #7: "Q4 product launch", scheduled for
    2026-12-24, appeared under "Last 30 days" on 2026-12-05).

    Boundaries are instants, inclusive at both ends; the caller's window is the same for an
    organization in any timezone.
    """
    return or_(
        and_(Event.start_time >= since, Event.start_time <= until),
        and_(Event.end_time >= since,
             or_(Event.start_time.is_(None), Event.start_time <= until)),
        Event.status.in_(ON_AIR_STATUSES),
        and_(Event.start_time.is_(None), Event.created_at >= since),
        Event.id.in_(select(BroadcastSession.event_id).where(BroadcastSession.started_at >= since)),
    )


def display_states(db, events, now: datetime | None = None) -> dict:
    """{event_id: (display_status, start_overdue)} for a page of events, in one query.

    `start_overdue` is true for any pre-live, non-draft event past start + grace that never
    went live; a Scheduled one is then shown as Missed, the others keep their status and the
    console notes the passed start time."""
    cutoff = (now or datetime.now(timezone.utc)) - start_grace()
    candidates = [e.id for e in events
                  if e.status in _OVERDUE_FROM_STATUSES and e.start_time is not None
                  and _utc(e.start_time) < cutoff]
    aired = set(db.scalars(select(BroadcastSession.event_id).where(
        BroadcastSession.event_id.in_(candidates), BroadcastSession.started_at.isnot(None),
    )).all()) if candidates else set()
    out = {}
    for e in events:
        overdue = e.id in candidates and e.id not in aired
        status = DISPLAY_MISSED if overdue and e.status in MISSED_FROM_STATUSES else e.status
        out[e.id] = (status, overdue)
    return out

# Sortable columns for GET /events, as an explicit map. A whitelist rather than
# getattr(Event, name): the value arrives from the browser, and a map can only ever yield a
# column written down here. An unknown name falls back to created_at.
#
# "registered" is the one entry that is not a plain column — see the outer join in
# list_events. It is here because the Audience page's whole subject is registration, and a
# header that sorts only the rows already on screen answers a different question from the
# one it appears to.
_EVENT_SORTS = {
    "created_at": Event.created_at,
    "start_time": Event.start_time,
    "title": Event.title,
    "status": Event.status,
    "visibility": Event.visibility,
    "registration_limit": Event.registration_limit,
}
_SORT_REGISTERED = "registered"


# ── Lifecycle validation (pure — unit-testable without a DB) ──────────────────
#
# An explicit allow-list (models/event.py draws the same graph). It used to be a short list
# of refusals with "other transitions are permitted", which let a raw PATCH move an event
# anywhere nobody had thought to forbid: processing -> rehearsal, cancelled -> scheduled,
# live -> cancelled with the room still running, or straight to "live" with no broadcast.

EVENT_TRANSITIONS = {
    "draft": ("published", "scheduled", "cancelled", "archived"),
    "published": ("scheduled", "ready_to_arm", "live", "cancelled"),
    "scheduled": ("ready_to_arm", "live", "cancelled"),
    # "Mark not ready" steps back to the announced state; arming needs readiness.
    "ready_to_arm": ("armed", "published", "scheduled", "cancelled"),
    # Disarm steps back to ready_to_arm.
    "armed": ("ready_to_arm", "live", "cancelled"),
    "live": ("degraded", "ended"),
    "degraded": ("live", "ended"),
    "ended": ("archived",),
    "cancelled": ("archived",),
    # Unarchive restores the status the event was archived from, and only that.
    "archived": ARCHIVABLE_STATUSES,
}

_SYSTEM_ONLY = {
    "live": "An event goes live only when its broadcast starts. Use Go Live in the host console.",
    "degraded": "Degraded is set by the platform when a live broadcast's media drops.",
    "ended": "An event ends when its broadcast is ended. Use End Event.",
}

# Why a target is unreachable from where the event is now, by target.
_WRONG_PREDECESSOR = {
    "published": "Only a draft can be published",
    "scheduled": "Only a draft or published event can be scheduled",
    "ready_to_arm": "Must be published or scheduled before marking ready to arm",
    "armed": "Must be ready_to_arm before arming",
    "live": "Cannot go live unless the event is published, scheduled or armed",
    "degraded": "Only a live event can be marked degraded",
    "ended": "Cannot end an event that is not live",
    "archived": "Only a draft, ended or cancelled event can be archived",
}

# A scheduled start this far in the past is a clock difference, not a past event.
SCHEDULE_CLOCK_SKEW = timedelta(minutes=1)


def is_valid_timezone(tz: str | None) -> bool:
    if not tz:
        return True
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
        return True
    except Exception:
        return False


def schedule_error(start_time, now: datetime | None = None) -> str | None:
    """Why `start_time` cannot be a Scheduled event's start, or None."""
    if start_time is None:
        return "Set a start date and time before scheduling the event"
    now = now or datetime.now(timezone.utc)
    when = start_time if start_time.tzinfo else start_time.replace(tzinfo=timezone.utc)
    if when < now - SCHEDULE_CLOCK_SKEW:
        return "The start time is in the past. Choose a future start time to schedule the event"
    return None


def status_transition_error(
    current: str, new: str, title,
    *, readiness_ready: bool | None = None, readiness_reasons: list[str] | None = None,
    start_time=None, actor: str = "person", now: datetime | None = None,
) -> str | None:
    """Return an error message if current -> new is not allowed, else None.

    `actor` is who is asking: "person" (the PATCH lifecycle route), "platform" (Go Live, the
    media sampler, the End teardown — the only callers that may enter live/degraded/ended,
    because only they actually start, measure or stop a broadcast) or "archive" (the
    archive/unarchive endpoints, which also record the status to restore).

    `readiness_ready` gates armed and MUST be explicitly True (not just not-False) for the
    caller to arm — this is the spec's "non-waivable" guard, so an omitted/None value blocks
    rather than silently passing. `start_time` is required (and must not be past) to enter
    scheduled."""
    if new == current:
        return None
    if new not in EVENT_STATUSES:
        return f"'{new}' is not an event status"
    allowed = EVENT_TRANSITIONS.get(current)
    if allowed is None:
        return f"This event has a retired status ('{current}') and must be migrated first"
    if new not in allowed:
        if new == "live" and current in ("cancelled", "ended", "archived"):
            return {"cancelled": "A cancelled event can't go live",
                    "ended": "An event that has ended can't go live again",
                    "archived": "An archived event can't go live"}[current]
        if new == "cancelled":
            return ("A live event can't be cancelled. End the broadcast instead"
                    if current in ON_AIR_STATUSES else "Only an event that hasn't gone live can be cancelled")
        if current == "cancelled":
            return "A cancelled event can't be reopened"
        if current == "ended":
            return "An event that has ended can't be moved back"
        if current == "archived":
            return "An archived event can only be restored to the status it was archived from"
        return _WRONG_PREDECESSOR.get(new, f"Cannot move an event from {current} to {new}")
    if actor == "archive":
        if "archived" not in (new, current):
            return "Archive and Unarchive only move events in and out of the archive"
    elif "archived" in (new, current):
        return ("Use Unarchive to restore an archived event" if current == "archived"
                else "Use Archive to archive an event")
    elif actor != "platform" and new in _SYSTEM_ONLY:
        return _SYSTEM_ONLY[new]
    if new in ("published", "scheduled") and not (title and str(title).strip()):
        return "Cannot schedule an event without a title" if new == "scheduled" else "Cannot publish an event without a title"
    if new == "scheduled":
        err = schedule_error(start_time, now)
        if err:
            return err
    if new == "armed" and readiness_ready is not True:
        reasons = f": {'; '.join(readiness_reasons)}" if readiness_reasons else ""
        return f"Cannot arm — readiness checks have not passed{reasons}"
    return None


def viewer_status_of(ev) -> str:
    """The status a viewer is shown. Archiving tidies the organization's own list; to anyone
    following a link the event is still what it was (an ended event keeps its replay)."""
    if ev.status == "archived":
        return ev.previous_status if ev.previous_status in ARCHIVABLE_STATUSES else "ended"
    return ev.status


# Category -> minimum risk tier (doc Sec. 4.1/4.2: "Category sets the minimum risk class...
# Memorials default here and cannot be downgraded"). Only the memorial category has a
# defined floor in the current registry; every other category stays at the r0 baseline
# until later categories get their own entries.
CATEGORY_MIN_RISK_TIER = {"Funeral / Memorial": "r2"}
_RISK_ORDER = {"r0": 0, "r1": 1, "r2": 2, "r3": 3}


_CATEGORY_MIN_RISK_TIER_NORMALIZED = {k.strip().lower(): v for k, v in CATEGORY_MIN_RISK_TIER.items()}


def _normalize_category(category: str | None) -> str:
    return (category or "").strip().lower()


def category_min_risk_tier(category: str | None) -> str:
    return _CATEGORY_MIN_RISK_TIER_NORMALIZED.get(_normalize_category(category), "r0")


def is_memorial_category(category: str | None) -> bool:
    """Whether this event is in the memorial category. CLASSIFICATION ONLY.

    It used to gate audience interaction (no chat, Q&A, polls, raise-hand or reactions) and
    force visibility to private. That restriction is retired: the category no longer changes
    what an event may do, and nothing in this module or in services/broadcast.py consults this
    to block a feature any more.

    Kept because it is still a correct classifier and callers may want it for reporting, and
    because it keys off the same registry category_min_risk_tier reads — which DOES still
    matter, for the commercial risk floor.

    Case/whitespace-insensitive, so " Funeral / Memorial " classifies the same as the exact
    registry string. It does NOT catch a synonym ("Celebration of Life"); the registry has one
    entry today, and widening it to an alias list would be a deliberate product decision."""
    return _normalize_category(category) in _CATEGORY_MIN_RISK_TIER_NORMALIZED




def elevated_risk_tier(category: str | None, proposed: str) -> str:
    """The risk tier to actually store: never below the category's floor. Category alone
    can only raise a tier, never lower one an operator or commercial order explicitly set
    higher — so this is safe to apply unconditionally on every write."""
    minimum = category_min_risk_tier(category)
    return minimum if _RISK_ORDER[minimum] > _RISK_ORDER.get(proposed, 0) else proposed


# ── Slugs (unique within org) ─────────────────────────────────────────────────

def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or "event"


def event_slug_taken(db, org_id, slug, exclude_id=None) -> bool:
    stmt = select(Event.id).where(
        func.lower(Event.slug) == slug.lower(),
        Event.org_id == org_id,
        Event.deleted_at.is_(None),
    )
    if exclude_id is not None:
        stmt = stmt.where(Event.id != exclude_id)
    return db.scalar(stmt) is not None


def unique_event_slug(db, org_id, base: str, exclude_id=None) -> str:
    base = slugify(base)
    candidate, n = base, 1
    while event_slug_taken(db, org_id, candidate, exclude_id):
        candidate = f"{base}-{n}"
        n += 1
    return candidate


# ── Events ────────────────────────────────────────────────────────────────────

def list_events(db, org_id, q=None, status=None, host_id=None, date_from=None, date_to=None,
                sort_by="created_at", order="desc", page=1, page_size=20, display_status=None,
                now: datetime | None = None,
                window: tuple[datetime, datetime] | None = None):
    """`window` is a reporting window (since, until) from services/org.reporting_window: the
    Audience page's table uses the same window, and so the same events, as its KPI row,
    attendance and insights. `date_from`/`date_to` keep their plain start-time meaning."""
    stmt = select(Event).where(Event.org_id == org_id, Event.deleted_at.is_(None))
    if window is not None:
        stmt = stmt.where(reporting_window_clause(*window))
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(func.lower(Event.title).like(like),
                              func.lower(Event.description).like(like),
                              func.lower(Event.slug).like(like)))
    if status:
        stmt = stmt.where(Event.status == status)
    elif not display_status:
        stmt = stmt.where(Event.status != "archived")
    # The DISPLAY filter (what the Events page shows): "missed" is derived, and "scheduled"
    # means still upcoming — a Missed event is not offered as Scheduled. Any other value is
    # the canonical status itself. `status` above keeps its canonical meaning for every
    # existing caller.
    if display_status == DISPLAY_MISSED:
        stmt = stmt.where(missed_clause(now))
    elif display_status == DISPLAY_ON_AIR:
        stmt = stmt.where(Event.status.in_(ON_AIR_STATUSES))
    elif display_status == DISPLAY_UPCOMING:
        stmt = stmt.where(Event.status.in_(UPCOMING_STATUSES), ~overdue_clause(now))
    elif display_status:
        stmt = stmt.where(Event.status == display_status)
        if display_status in MISSED_FROM_STATUSES:
            stmt = stmt.where(~missed_clause(now))
    if host_id:
        stmt = stmt.where(Event.created_by == host_id)
    if date_from:
        stmt = stmt.where(Event.start_time >= date_from)
    if date_to:
        stmt = stmt.where(Event.start_time <= date_to)

    if sort_by == _SORT_REGISTERED:
        # Order by how many people registered. outerjoin + coalesce so an event with no
        # registrations sorts as 0 rather than dropping out of the result entirely.
        counts = (
            select(EventRegistration.event_id.label("eid"), func.count().label("n"))
            .group_by(EventRegistration.event_id)
            .subquery()
        )
        stmt = stmt.outerjoin(counts, counts.c.eid == Event.id)
        col = func.coalesce(counts.c.n, 0)
    else:
        col = _EVENT_SORTS.get(sort_by, Event.created_at)
    # id breaks ties so paging is deterministic — without it two events sharing a sort value
    # could swap between pages and hide a row.
    stmt = stmt.order_by(asc(col) if order == "asc" else desc(col),
                         asc(Event.id) if order == "asc" else desc(Event.id))

    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    items = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    return items, total


def status_counts(db, org_id) -> dict:
    """{status: n} for one organization's live (not deleted) events, every status present."""
    rows = db.execute(
        select(Event.status, func.count()).where(Event.org_id == org_id, Event.deleted_at.is_(None))
        .group_by(Event.status)
    ).all()
    found = dict(rows)
    return {status: int(found.get(status, 0)) for status in EVENT_STATUSES}


def listed_total(counts: dict) -> int:
    """How many events GET /events lists with no filter, from `status_counts`' CANONICAL counts.

    list_events' own default is every non-deleted event except archived, so this is every
    status except archived. Bug #14: the Events page summed every key of `display_counts`.
    That dict also carries the derived `upcoming` bucket, an aggregate of statuses already
    counted under their own names, so each upcoming event was counted twice: the card read 05
    over a list of 3. Never pass `display_counts` here.
    """
    return sum(int(n) for status, n in counts.items()
               if status in EVENT_STATUSES and status != "archived")


def display_status_counts(db, org_id, now: datetime | None = None) -> dict:
    """status_counts as the Events page shows them: Missed counted on its own and NOT in
    Scheduled, which then means upcoming only; upcoming counts all pre-live events not overdue."""
    counts = status_counts(db, org_id)
    missed = db.scalar(select(func.count()).select_from(Event).where(
        Event.org_id == org_id, Event.deleted_at.is_(None), missed_clause(now))) or 0
    counts["scheduled"] = max(0, counts.get("scheduled", 0) - int(missed))
    counts[DISPLAY_MISSED] = int(missed)
    upcoming = db.scalar(select(func.count()).select_from(Event).where(
        Event.org_id == org_id, Event.deleted_at.is_(None),
        Event.status.in_(UPCOMING_STATUSES), ~overdue_clause(now))) or 0
    counts[DISPLAY_UPCOMING] = int(upcoming)
    return counts


def registration_counts(db, event_ids) -> dict:
    """{event_id: registered} for the given events, in ONE grouped query.

    Kept separate from list_events so the count is paid for only by callers that render it,
    and so it stays a single round trip rather than a per-row subquery — the Audience page
    lists up to a page of events at a time and an N+1 here would be a query per row.

    An event with no registrations is absent from the result; callers map that to 0, which is
    a real measurement ("nobody registered"), not missing data.
    """
    if not event_ids:
        return {}
    rows = db.execute(
        select(EventRegistration.event_id, func.count())
        .where(EventRegistration.event_id.in_(list(event_ids)))
        .group_by(EventRegistration.event_id)
    ).all()
    return {eid: n for eid, n in rows}


def get_event(db, org_id, event_id) -> Event | None:
    return db.scalar(
        select(Event).where(Event.id == event_id, Event.org_id == org_id, Event.deleted_at.is_(None))
    )


def get_event_unscoped(db, event_id) -> Event | None:
    """Not org-scoped: the /watch page is reachable by a signed-out visitor, who by
    definition isn't a member of the event's org. The endpoint itself enforces
    visibility (private events still require the caller to belong to the org)."""
    return db.scalar(select(Event).where(Event.id == event_id, Event.deleted_at.is_(None)))


def create_event(db, org_id, created_by, data, slug, *, actor: User | None = None) -> Event:
    fields = data.model_dump(exclude={"slug"})
    # risk_tier STAYS: it feeds the commercial subsystem (service profiles, cancellation
    # policy matching, order pricing, readiness/operational-acceptance gates in
    # crud/commercial.py) and never touched visibility or audience features.
    fields["risk_tier"] = elevated_risk_tier(fields.get("category"), "r0")
    ev = Event(org_id=org_id, created_by=created_by, slug=slug, **fields)
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


def update_event(db, event: Event, fields: dict, *, actor: User | None = None) -> Event:
    for key, value in fields.items():
        setattr(event, key, value)
    db.commit()
    db.refresh(event)
    return event


def soft_delete_event(db, event: Event) -> None:
    event.deleted_at = datetime.now(timezone.utc)
    db.commit()


# ── Assignments (host / speaker) ───────────────────────────────────────────────

def valid_member_ids(db, org_id, user_ids) -> set:
    """Subset of user_ids that are live members of this org."""
    if not user_ids:
        return set()
    rows = db.scalars(
        select(User.id).where(User.id.in_(user_ids), User.org_id == org_id, User.deleted_at.is_(None))
    ).all()
    return set(rows)


def list_assignees(db, event_id, role) -> list:
    return db.scalars(
        select(User)
        .join(EventAssignment, EventAssignment.user_id == User.id)
        .where(EventAssignment.event_id == event_id, EventAssignment.role == role,
               User.deleted_at.is_(None))
        .order_by(User.full_name)
    ).all()


def is_assigned(db, event_id, user_id, role) -> bool:
    return db.scalar(
        select(EventAssignment.id).where(
            EventAssignment.event_id == event_id,
            EventAssignment.user_id == user_id,
            EventAssignment.role == role,
        )
    ) is not None


def console_access(db, event, user) -> dict:
    """What console access this user actually has to THIS event.

    The one authoritative answer, and it is deliberately the same rule
    services/moderation.resolve_ctx uses to decide `can_host` on the live socket - so the
    routing decision a browser makes and the broadcast control the server grants can never
    disagree.

    ACCOUNT role and EVENT role are different things:

      User.role         a persona on the organization ("host", "moderator", "org_admin"...).
                        Being a "host" account does NOT mean you run any particular event.
      EventAssignment   who runs THIS event. This is what grants broadcast control.

    org_admin/super_admin run their own organization's events by virtue of running the
    organization, which is why they are not required to hold an assignment row.
    """
    roles = set(db.scalars(
        select(EventAssignment.role).where(
            EventAssignment.event_id == event.id,
            EventAssignment.user_id == user.id,
        )
    ).all())
    org_authority = user.role in ("org_admin", "super_admin")
    return {
        "event_id": str(event.id),
        "assigned_roles": sorted(roles),
        # Broadcast control. An unassigned "host"-persona account gets False here, which is
        # exactly the case that was routing people into a read-only Producer Console.
        "can_host": bool(org_authority or "host" in roles),
        "can_moderate": bool(org_authority or (roles & {"host", "moderator"})),
        "can_contribute": "speaker" in roles,
        # True when the access comes from running the organization rather than from an
        # assignment, so a caller can tell "I was put on this event" from "I own the org".
        "via_org_role": org_authority and not roles,
    }


def list_my_assignments(db, user, *, statuses=None) -> list:
    """Events this user is assigned to, newest scheduled first.

    Assignment rows only - an org_admin's implicit authority over every event in their
    organization is NOT expanded here, because "events I was put on" is a different question
    from "events I could run", and a 200-event organization would drown the answer.
    """
    stmt = (
        select(Event, EventAssignment.role)
        .join(EventAssignment, EventAssignment.event_id == Event.id)
        .where(EventAssignment.user_id == user.id,
               Event.org_id == user.org_id,
               Event.deleted_at.is_(None))
        .order_by(Event.start_time.desc().nullslast())
    )
    if statuses:
        stmt = stmt.where(Event.status.in_(tuple(statuses)))
    seen = {}
    for event, role in db.execute(stmt).all():
        entry = seen.setdefault(event.id, {"event": event, "roles": []})
        if role not in entry["roles"]:
            entry["roles"].append(role)
    return list(seen.values())


def set_assignees(db, event, role, user_ids) -> None:
    """Replace the full set of `role` assignees for the event."""
    for a in db.scalars(
        select(EventAssignment).where(EventAssignment.event_id == event.id, EventAssignment.role == role)
    ).all():
        db.delete(a)
    db.flush()
    for uid in dict.fromkeys(user_ids):  # dedupe, keep order
        db.add(EventAssignment(event_id=event.id, user_id=uid, role=role))
    db.commit()


# ── Registrations (self-serve, anonymous) ─────────────────────────────────────

def get_registration(db, event_id, email) -> EventRegistration | None:
    return db.scalar(
        select(EventRegistration).where(
            EventRegistration.event_id == event_id,
            EventRegistration.email == email.lower(),
        )
    )


def count_registrations(db, event_id) -> int:
    return db.scalar(
        select(func.count()).select_from(EventRegistration).where(EventRegistration.event_id == event_id)
    )


def create_registration(db, event_id, name, email, invited_by=None, country_code=None) -> EventRegistration:
    # country_code: optional, already validated against app/countries.py by the schema.
    reg = EventRegistration(event_id=event_id, name=name, email=email.lower(), invited_by=invited_by,
                            country_code=country_code)
    db.add(reg)
    db.commit()
    db.refresh(reg)
    return reg


def list_registrations(db, event_id) -> list[EventRegistration]:
    return db.scalars(
        select(EventRegistration)
        .where(EventRegistration.event_id == event_id)
        .order_by(EventRegistration.created_at)
    ).all()


def list_feedback(db, event_id, role: str | None = None) -> list[EventFeedback]:
    """Feedback rows for an event, newest first. `role` filters to "host" or "viewer" —
    the host dashboard only wants viewer feedback, and the organizer's event page only
    wants the host's own; leaving it unset returns everything."""
    stmt = select(EventFeedback).where(EventFeedback.event_id == event_id)
    if role:
        stmt = stmt.where(EventFeedback.role == role)
    return db.scalars(stmt.order_by(EventFeedback.created_at.desc())).all()


# ── Contributor (speaker) backstage invitations ────────────────────────────────
# EventAssignment(role="speaker") stays the eligibility list; ContributorSession is the
# per-event invitation + runtime backstage state for one of those assignees (see
# models/live.py's ContributorSession docstring — presence in services/bus.py is
# ephemeral and can't hold consent/preflight/rehearsal across a dropped room).

def get_contributor_session(db, event_id, user_id) -> ContributorSession | None:
    return db.scalar(
        select(ContributorSession).where(
            ContributorSession.event_id == event_id, ContributorSession.user_id == user_id,
        )
    )


def upsert_contributor_invite(db, event: Event, user: User, invited_by_id, *, join_window_start,
                              join_window_end, expires_at, contribution_method, consent_notice,
                              support_contact) -> ContributorSession:
    """(Re-)invite an assigned speaker. Re-inviting resets `state` to "waiting" — a fresh
    invite means a fresh backstage session, not a resumption of whatever the last one
    reached (consent/preflight from a stale invite must not silently carry over)."""
    s = get_contributor_session(db, event.id, user.id)
    if s is None:
        s = ContributorSession(event_id=event.id, org_id=event.org_id, user_id=user.id,
                               identity=str(user.id))
        db.add(s)
    s.state = "waiting"
    s.invited_at = datetime.now(timezone.utc)
    s.invited_by = invited_by_id
    s.join_window_start = join_window_start
    s.join_window_end = join_window_end
    s.expires_at = expires_at
    s.contribution_method = contribution_method or "livekit_browser"
    s.consent_notice = consent_notice
    s.support_contact = support_contact
    s.consent_given, s.consent_at = False, None
    s.preflight_result = None
    s.rehearsal_complete, s.rehearsal_at = False, None
    s.removed_by, s.removed_at, s.removed_reason = None, None, None
    db.commit()
    db.refresh(s)
    return s


def revoke_contributor_session(db, session: ContributorSession) -> ContributorSession:
    session.state = "removed"
    session.expires_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(session)
    return session


def get_registration_by_id(db, event_id, registration_id) -> EventRegistration | None:
    return db.scalar(
        select(EventRegistration).where(
            EventRegistration.id == registration_id, EventRegistration.event_id == event_id,
        )
    )


# One-device claim on a private event's personal invite token — see EventRegistration's
# docstring. Reuses _hash_link_token's sha256 scheme further down this file.

def claim_registration(db, reg: EventRegistration) -> str:
    """First successful use of a private event's invite token claims this row to one
    device. Returns the raw claim secret to set as an httpOnly cookie; only its hash is
    stored, so a leaked DB row alone can't forge a claim."""
    raw = secrets.token_urlsafe(32)
    reg.claim_token_hash = _hash_link_token(raw)
    reg.claimed_at = datetime.now(timezone.utc)
    db.commit()
    return raw


def claim_matches(reg: EventRegistration, raw: str | None) -> bool:
    return bool(raw) and reg.claim_token_hash == _hash_link_token(raw)


def list_replay_candidates(db, event_id) -> list[LiveRecording]:
    """Finished, actually-captured recordings for this event, primary-role first and newest
    within each role — what a viewer's replay link points at. `enforced=False` rows (LiveKit
    egress unavailable) are excluded: there is no file behind them. Returns every candidate,
    not just the newest, because the caller verifies each against GCS and a "stopped" row can
    still turn out to have no real file behind it (see services.livekit.object_exists) — the
    next candidate (secondary, or the next-newest) is the fallback.

    Under dual recording (services/broadcast.py._recording_start), `role` distinguishes the
    canonical primary path from its secondary/backup — a viewer should always land on the
    primary's file when it's actually there, not whichever egress happened to finish first.

    `validation_status="failed"` rows are excluded outright — services/validation.py only
    marks a path failed when it genuinely couldn't be read back, so serving it would hand a
    viewer a broken file even though `enforced`/a stopped status say a row exists.
    `validation_status="valid"` sorts ahead of `degraded`/unset (single-path events, which
    are never run through comparison at all) — the confirmed-good source wins over an
    unverified one, same tie-break precedence the role ordering already established."""
    role_order = case((LiveRecording.role == "primary", 0), (LiveRecording.role == "secondary", 1), else_=0)
    validation_order = case((LiveRecording.validation_status == "valid", 0), else_=1)
    return db.scalars(
        select(LiveRecording)
        .where(
            LiveRecording.event_id == event_id, LiveRecording.status == "stopped",
            LiveRecording.enforced.is_(True),
            # NOT `!= "failed"` — SQL's three-valued logic makes that silently drop every
            # NULL row too (i.e. every single-path event, which never gets a
            # validation_status at all), which would have broken replay for the common
            # case while looking like it only excluded the rare failed-validation one.
            or_(LiveRecording.validation_status.is_(None), LiveRecording.validation_status != "failed"),
        )
        .order_by(validation_order, role_order, LiveRecording.stopped_at.desc())
    ).all()


# ── Access links (revocable, shareable — the link-based counterpart to registrations) ─────
# Mirrors crud/organization.py's invitation tokens: the raw token is returned once by
# create/rotate and never stored, only its sha256 hash (_hash_link_token).

def _hash_link_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def list_access_links(db, event_id) -> list[EventAccessLink]:
    return db.scalars(
        select(EventAccessLink)
        .where(EventAccessLink.event_id == event_id)
        .order_by(EventAccessLink.created_at.desc())
    ).all()


def get_access_link(db, event_id, link_id) -> EventAccessLink | None:
    return db.scalar(
        select(EventAccessLink).where(EventAccessLink.id == link_id, EventAccessLink.event_id == event_id)
    )


def create_access_link(db, event_id, org_id, created_by, label, expires_in_days) -> tuple[EventAccessLink, str]:
    raw = secrets.token_urlsafe(32)
    link = EventAccessLink(
        event_id=event_id, org_id=org_id, label=label, token_hash=_hash_link_token(raw), created_by=created_by,
        expires_at=datetime.now(timezone.utc) + timedelta(days=expires_in_days) if expires_in_days else None,
    )
    db.add(link)
    db.commit()
    db.refresh(link)
    return link, raw


def rotate_access_link(db, link: EventAccessLink, expires_in_days) -> tuple[EventAccessLink, str]:
    """Re-secrets the same row for a lost or revoked link: fresh token, fresh usage stats,
    and — deliberately — un-revokes it, since regenerating a revoked link is how the UI lets
    an admin bring an audience back without recreating the row's label/history."""
    raw = secrets.token_urlsafe(32)
    link.token_hash = _hash_link_token(raw)
    link.revoked_at = None
    link.uses = 0
    link.last_used_at = None
    link.expires_at = datetime.now(timezone.utc) + timedelta(days=expires_in_days) if expires_in_days else None
    db.commit()
    db.refresh(link)
    return link, raw


def revoke_access_link(db, link: EventAccessLink) -> EventAccessLink:
    link.revoked_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(link)
    return link


def delete_access_link(db, link: EventAccessLink) -> None:
    db.delete(link)
    db.commit()


def find_access_link(db, event_id, raw: str) -> EventAccessLink | None:
    """The three rules a link must pass to admit a viewer: belongs to this event, not
    revoked, not expired. Recording a use is a side effect of a successful lookup here —
    the only place usage is counted, since the raw token only ever reaches this check via a
    link someone actually opened."""
    if not raw:
        return None
    link = db.scalar(
        select(EventAccessLink).where(
            EventAccessLink.event_id == event_id,
            EventAccessLink.token_hash == _hash_link_token(raw),
        )
    )
    if link is None or link.revoked_at is not None:
        return None
    if link.expires_at and link.expires_at < datetime.now(timezone.utc):
        return None
    link.uses += 1
    link.last_used_at = datetime.now(timezone.utc)
    db.commit()
    return link


def resolve_access_credential(db, event_id, credential: str | None) -> tuple[EventAccessLink, str | None] | None:
    """(link, per-browser value) for whatever a viewer presents as `link`, or None.

    Two forms, both accepted by GET /watch and the live socket:
      * a link PASS (services/invitation_links.py) — what the viewer page now stores after
        exchanging a `#link=` secret. Verified against the row: same event, not revoked,
        not expired, minted from the link's CURRENT secret. Not counted as a use: the open
        that minted it already was (POST /events/{id}/invitation).
      * the raw link token itself — every link issued before the fragment URLs, and any
        client that still sends one. Unchanged: find_access_link, which counts the use.
    """
    from ..services import invitation_links

    if not credential:
        return None
    if not invitation_links.is_link_pass(credential):
        link = find_access_link(db, event_id, credential)
        return (link, None) if link else None
    parsed = invitation_links.parse_link_pass(credential)
    if parsed is None:
        return None
    link = get_access_link(db, event_id, parsed[0])
    if link is None or link.revoked_at is not None:
        return None
    if link.expires_at and link.expires_at < datetime.now(timezone.utc):
        return None
    if not invitation_links.verify_link_pass(credential, link):
        return None
    return link, parsed[1]


def get_org_recording(db, org_id, recording_id) -> LiveRecording | None:
    """A single recording, scoped through its event's org_id (not the recording's own
    org_id copy — see list_org_recordings)."""
    return db.scalar(
        select(LiveRecording)
        .join(Event, Event.id == LiveRecording.event_id)
        .where(LiveRecording.id == recording_id, Event.org_id == org_id)
    )


def get_org_ingress_endpoint(db, org_id, endpoint_id) -> LiveIngressEndpoint | None:
    """A single live input, scoped through its event's org_id — same posture as
    get_org_recording."""
    return db.scalar(
        select(LiveIngressEndpoint)
        .join(Event, Event.id == LiveIngressEndpoint.event_id)
        .where(LiveIngressEndpoint.id == endpoint_id, Event.org_id == org_id)
    )


def list_org_ingress_endpoints(db, org_id) -> list[tuple[LiveIngressEndpoint, Event]]:
    """Every live input across the org, newest first — the org-wide Live Inputs page.
    Joined to Event for title, same reasoning as list_org_recordings."""
    rows = db.execute(
        select(LiveIngressEndpoint, Event)
        .join(Event, Event.id == LiveIngressEndpoint.event_id)
        .where(Event.org_id == org_id)
        .order_by(LiveIngressEndpoint.created_at.desc())
    ).all()
    return list(rows)


def list_event_recordings(db, org_id, event_id, limit: int = 50) -> list[LiveRecording]:
    """EVERY recording attempt for one event, newest first — including the ones that captured
    nothing.

    Deliberately different from list_org_recordings below, which is the playable LIBRARY and
    so filters to status=stopped + enforced=True. An event's own Recording tab has the
    opposite job: it must explain what happened. A run that never reached LiveKit egress (bad
    GCS credential, egress unavailable) leaves a row with enforced=False and a real `error`,
    and hiding it is what made a failed capture indistinguishable from never having pressed
    Record.

    Org-scoped through Event.org_id, not LiveRecording.org_id, so a stale org_id copied onto
    the recording row can never leak another tenant's capture — same rule as every other
    isolation check in this module.
    """
    return list(db.scalars(
        select(LiveRecording)
        .join(Event, Event.id == LiveRecording.event_id)
        .where(Event.org_id == org_id, LiveRecording.event_id == event_id)
        .order_by(LiveRecording.started_at.desc())
        .limit(limit)
    ).all())


# Capture states that belong in the org library: the capture is over and a file either
# exists or is still being finalised. "recording"/"paused" are live and belong to the host
# console; "failed" never produced a file and stays on the event's own diagnostics tab.
LIBRARY_STATUSES = ("stopped", "processing")


def recording_list_state(rec: LiveRecording) -> str:
    """The same verdict vocabulary as recording_library_state, WITHOUT a storage round trip.

    For list views that cannot afford a GCS existence check per row (the Super Admin Media
    console lists up to 200). Uses only PERSISTED evidence, and is stricter about "ready" than a
    naive reading of the row would be:

        ready        stopped + enforced + size_bytes recorded. size_bytes is written ONLY by
                     record_egress_result from the provider's own file result, so its presence
                     means LiveKit reported a finished file. A `file_url` string is NOT
                     evidence: it is the key we ASKED egress to write, set before any upload.
        unverified   stopped + enforced, but the provider never reported a file size. It may
                     well be fine; nothing persisted proves it. Resolved on playback, which
                     does the real existence check (recording_library_state).
        processing / in_progress / failed   as the row says.
        other        a status this function does not know (or none at all). Counted, so totals
                     add up, but never guessed at: only a STOPPED row can be ready/unverified.

    `unverified` exists because the alternatives were both false: calling it "ready" claims a
    file nobody confirmed, and calling it "storage_unavailable" claims a missing file nobody
    checked for.
    """
    if rec.status in ("recording", "paused"):
        return "in_progress"
    if rec.status == "failed" or not rec.enforced:
        return "failed"
    if rec.status == "processing":
        return "processing"
    if rec.status != "stopped":
        return "other"
    if rec.size_bytes is not None:
        return "ready"
    return "unverified"


def recording_library_state(rec: LiveRecording, url: str | None) -> str:
    """THE verdict on one recording row — ready | processing | storage_unavailable | failed.

    One function, called by both the org library and the event's Recording tab, because the
    reported bug was precisely that those two pages read the same row differently: the event
    tab showed a recording the library insisted did not exist. Any page that derives its own
    answer from the raw columns will drift again, so the columns stop being the interface and
    this is.

    `url` is the caller's already-resolved signed URL. It is an INPUT rather than something
    computed here because signing is an I/O call the caller batches, and because since
    livekit.signed_url started verifying existence, "we could not produce a URL" is exactly
    the evidence that distinguishes a finished-and-playable recording from one whose object
    is not in the bucket. That distinction is not derivable from the row alone: `enforced`
    only says LiveKit ACCEPTED the job, and `status` only says the capture stopped.
    """
    if rec.status == "failed" or not rec.enforced:
        return "failed"
    if rec.status == "processing":
        return "processing"
    if url:
        return "ready"
    # Terminal, enforced, and yet nothing signable is behind it.
    return "storage_unavailable"


def recording_row_state(rec: LiveRecording, url: str | None) -> str:
    """recording_library_state plus the live case, for any page that lists raw rows.

    A row still `recording`/`paused` is in progress, not a missing file. The event tab
    special-cased this inline; both pages now call this one function.
    """
    if rec.status in ("recording", "paused"):
        return "in_progress"
    return recording_library_state(rec, url)


def org_recording_summary(db, org_id) -> dict:
    """Counts over EVERY recording attempt in the org, for the library's header.

    The library lists captured recordings only (list_org_recordings), and that is deliberate:
    a failed attempt has no file and is explained on its event's Recording tab. But a library
    that says "0" while an attempt failed - or while a capture is still running - reads as
    "nothing happened". This is what lets the header say what DID happen, without listing
    unplayable rows as if they were recordings.

    Counted in SQL over all rows, not over the listed page, so it is right past the list cap.
    """
    scoped = (Event.id == LiveRecording.event_id, Event.org_id == org_id)
    library = (LiveRecording.status.in_(LIBRARY_STATUSES), LiveRecording.enforced.is_(True))
    failed = or_(LiveRecording.status == "failed", LiveRecording.enforced.is_(False))

    def count(*where):
        return int(db.scalar(select(func.count(LiveRecording.id)).join(Event, scoped[0])
                             .where(scoped[1], *where)) or 0)

    latest = db.execute(
        select(LiveRecording, Event).join(Event, scoped[0]).where(scoped[1], failed)
        .order_by(func.coalesce(LiveRecording.stopped_at, LiveRecording.started_at,
                                LiveRecording.created_at).desc())
        .limit(1)
    ).first()
    return {
        "library_total": count(*library),
        "in_progress": count(LiveRecording.status.in_(("recording", "paused"))),
        "failed_attempts": count(failed),
        "latest_failure": None if latest is None else {
            "event_id": str(latest[1].id),
            "event_title": latest[1].title,
            "at": latest[0].stopped_at or latest[0].started_at,
            "error": latest[0].error,
        },
    }


def list_org_recordings(db, org_id, limit: int = 100) -> list[tuple[LiveRecording, Event]]:
    """Every captured recording across the org, newest first — the org-wide Recordings
    library. Joined to Event for title/category; org-scoped via Event.org_id (matches every
    other org-isolation check in this module) rather than LiveRecording.org_id directly, so
    a stale org_id copy on the recording row can never leak a row from another tenant.

    Includes "processing" as well as "stopped". Listing only terminal rows meant a recording
    vanished from the library for the whole finalisation window while the event's own tab
    still showed it — the two pages disagreeing about the same row, which is the bug. It is
    listed with state="processing" and no URL, never as a playable item.
    """
    rows = db.execute(
        select(LiveRecording, Event)
        .join(Event, Event.id == LiveRecording.event_id)
        .where(Event.org_id == org_id, LiveRecording.status.in_(LIBRARY_STATUSES),
               LiveRecording.enforced.is_(True))
        .order_by(LiveRecording.stopped_at.desc())
        .limit(limit)
    ).all()
    return list(rows)
