"""Events API (/events/*). Management layer only — no streaming/chat/recording.

Isolation: every query is scoped to the caller's `user.org_id` from the JWT (never read
from the request) via security.org_scoped(), which super_admin bypasses — matching
_can_edit's and watch_event's own super_admin carve-outs elsewhere in this file. An
event_id from another org resolves to None -> 404 for everyone else.

Permissions:
  create / delete / assign host|speaker             -> org admin only
  edit (PATCH)                                     -> org admin, or a host who owns/hosts it
  read (list / get / view assignees)               -> any org member
"""
import logging
import uuid
from datetime import datetime, timezone

from fastapi.responses import JSONResponse
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..crud import commercial as commercial_crud
from ..crud import event as crud
from ..models.event import ON_AIR_STATUSES, PRE_LIVE_STATUSES
from ..db import get_db
from ..services import notifications as notif_svc
from ..email import (
    send_assignment_email, send_contributor_invite_email, send_event_created_email,
    send_registration_confirmation_email, send_viewer_invite_email,
    send_self_host_confirmation_email,
)
from ..models import (
    CONTRIBUTOR_ROLES,
    INCIDENT_REASON_CATEGORIES,
    NETWORK_TEST_SUPPORTED,
    SESSION_END_REASONS,
    TOKEN_PURPOSE_EVENT_ACCESS,
    TOKEN_PURPOSE_INVITATION,
    INTAKE_SECTIONS,
    Event,
    EventBrief,
    EventContributorGrant,
    EventIncident,
    EventIntake,
    PostEventReport,
    EventRehearsal,
    LiveRecording,
    User,
)
from ..schemas.admin import AdminUserOut, Page
from ..schemas.event import (
    DisplayStatus,
    EventStatus,
    ContributorAccept,
    ContributorInvite,
    ContributorRevoke,
    SessionEndIn,
    TechnicalCheckIn,
    IncidentCancelIn,
    IncidentStateIn,
    IntakeOpen,
    IntakeReopen,
    PlanningUpdate,
    RehearsalCreate,
    RehearsalOutcome,
    AccessLinkCreate, AccessLinkIssued, AccessLinkOut,
    AssignmentUpdate, ContributorInvite, ContributorSessionOut, EventCreate, EventOut,
    EventUpdate, FeedbackOut, InvitationRedeem, InvitationRedeemed,
    RegistrantOut, RegistrationCountryUpdate, RegistrationCreate, RegistrationOut, ViewerInviteCreate,
    WatchOut,
)
from ..security import (
    client_ip, create_registration_token, decode_registration_payload,
    get_current_user, get_current_user_optional, org_scoped, require_org_admin,
)
from ..services import broadcast as broadcast_svc
from ..services import livekit
from ..services import event_comms
from ..services import contributor_access
from ..services import event_closeout
from ..services import event_ops
from ..services import event_audit
from ..services import ops as ops_svc
from ..services import org as org_svc
from ..services import event_planning
from ..services import moderation as mod
from ..services import webhooks
from ..services import bus, event_overrun
from ..services import admission as admission_svc
from ..services import audience as audience_svc
from ..services import invitation_links
from ..services import playback_qoe

def claim_cookie_policy(request: Request) -> tuple[bool, str]:
    """`(secure, samesite)` for the one-device claim cookie on this request.

    Extracted from the route so the decision can be tested directly — it is security-relevant
    in both directions (too loose and the cookie travels where it should not; too strict and
    a genuine invitee is locked out of their own event), and it is not reachable through the
    endpoint without a full private-event fixture.

    ── SECURE ───────────────────────────────────────────────────────────────────────────────
    Cloud Run terminates TLS and forwards to this container over plain HTTP, so
    request.url.scheme alone reads "http" even in production — X-Forwarded-Proto is what
    actually says the browser connection was HTTPS. Deriving it from settings.APP_URL instead
    is a trap: this project's local .env often points APP_URL at the deployed prod URL even
    while running against 127.0.0.1, which would mark the cookie Secure and make the browser
    silently refuse to ever send it back over plain http — locking out the real invitee on
    their own next visit.

    ── SAMESITE: NONE OVER HTTPS, LAX OTHERWISE ─────────────────────────────────────────────
    Lax everywhere was correct while the only client was the web SPA, which is same-site with
    this API (one origin, one container — see the Dockerfile).

    The Android app is not. Its WebView serves the bundle from https://localhost and calls
    this API at the public origin, so every request from it is cross-site, and a Lax cookie is
    one the browser accepts and then never sends back. The failure is quiet and lands in the
    worst possible place: the claim would appear to be set, and the NEXT open of that private
    invite link would find no cookie, read as a different device, and refuse the genuine
    invitee entry to their own event.

    None is safe for THIS cookie, and the reasoning deliberately does not generalise to
    session cookies. It carries no authority: it is an opaque per-registration nonce that only
    ever answers "is this the same device that first opened this invite", and sending it
    cross-site is what it is for. There is no CSRF surface either — nothing is authorised by
    its presence, and a request carrying it can do nothing a request without it cannot beyond
    being recognised as the same device.

    Tied to `secure` because browsers reject SameSite=None without Secure outright, which over
    plain http would drop the cookie entirely rather than merely downgrade it — so local http
    development keeps Lax and keeps working.
    """
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    return secure, ("none" if secure else "lax")


log = logging.getLogger(__name__)

router = APIRouter(prefix="/events", tags=["events"])


def _get_event_or_404(db, user: User, event_id) -> Event:
    # org_scoped(), not crud.get_event()'s hard org_id filter: a super_admin managing
    # events from outside their own org (see _can_edit and watch_event's is_org_member,
    # which already assume this) would otherwise 404 before the permission check below
    # ever runs — the same bug this fixed in commercial.py's version of this helper.
    stmt = select(Event).where(Event.id == event_id, Event.deleted_at.is_(None))
    ev = db.scalar(org_scoped(stmt, Event, user))
    if ev is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    return ev


def _can_edit(db, ev: Event, user: User) -> bool:
    if user.role in ("org_admin", "super_admin"):
        return True
    # A host may edit only events they own (created) or are assigned to host.
    if user.role == "host" and (ev.created_by == user.id or crud.is_assigned(db, ev.id, user.id, "host")):
        return True
    return False


def _require_edit(db, ev: Event, user: User, action: str, message: str) -> None:
    """_can_edit, with the refusal RECORDED before it is raised.

    A member who is not an assigned host attempting to change an event is exactly the
    "denied sensitive action" the Activity & Audit view must show (ZST-ENG-DASH-001 NAV-17):
    the attempt, who made it and why it was refused - with nothing changed. Cross-org callers
    never reach here (_get_event_or_404 answers them with a non-disclosing 404 first), so a
    receipt is only ever written into the event's own organization."""
    if not _can_edit(db, ev, user):
        event_audit.deny(db, actor=user, event=ev, action=action, reason=event_audit.REASON_NOT_EVENT_HOST)
        raise HTTPException(status.HTTP_403_FORBIDDEN, message)


def _changed_fields(ev: Event, fields: dict) -> list[str]:
    """Names (never values) of the fields an update actually changes, for the audit receipt.
    `status` is reported separately as a transition; `risk_tier` is derived, not chosen."""
    return sorted(k for k, v in fields.items()
                  if k not in ("status", "risk_tier", "previous_status") and getattr(ev, k, None) != v)


def _with_display(db: Session, events) -> list[EventOut]:
    """EventOut rows carrying the display status the console shows (crud.display_states:
    "missed" for a Scheduled event past start + grace that never went live). One query for
    the whole list."""
    states = crud.display_states(db, events)
    out = []
    for e in events:
        row = EventOut.model_validate(e)
        row.display_status, row.start_overdue = states[e.id]
        out.append(row)
    return out


def _user_out(u: User) -> AdminUserOut:
    out = AdminUserOut.model_validate(u)
    out.organization_name = u.organization.name if u.organization else None
    return out


# ── CRUD ──────────────────────────────────────────────────────────────────────

@router.get("", response_model=Page)
def list_events(
    q: str | None = None,
    # Validated against the one status definition: an unknown or retired value is a 422,
    # never an empty page that looks like "no events". Omitted = every status except
    # archived (archiving is how an organization takes an event out of its working list).
    status_: EventStatus | None = Query(None, alias="status"),
    # The Events page's filter: a canonical status, or the derived "missed". Here
    # "scheduled" means still upcoming (a Missed event is listed under "missed").
    display_status: DisplayStatus | None = Query(None),
    host: uuid.UUID | None = Query(None, description="filter by created_by (event owner)"),
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    # A historical reporting window, decided here rather than by the browser's clock: the
    # last N days ENDING NOW, over exactly the events the Audience page's summary, attendance
    # and insights count (services/org.reporting_window). Omitted = no window, as before.
    range_: str | None = Query(None, alias="range", pattern="^(7d|30d|90d|12m)$"),
    sort_by: str = Query("created_at"),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    items, total = crud.list_events(db, user.org_id, q=q, status=status_, host_id=host,
                                    date_from=date_from, date_to=date_to,
                                    sort_by=sort_by, order=order, page=page, page_size=page_size,
                                    display_status=display_status,
                                    window=org_svc.reporting_window(range_) if range_ else None)
    # One grouped query for the whole page, not a subquery per row. Scoped implicitly: the
    # ids come from list_events, which already filtered on the caller's own org.
    counts = crud.registration_counts(db, [e.id for e in items])
    # Readiness only where it still means something: before go-live, and not for a draft
    # nobody has started preparing or an event already cancelled.
    readiness = ops_svc.readiness_many(db, [e for e in items if e.status in crud.UPCOMING_STATUSES])
    out = _with_display(db, items)
    for row in out:
        # 0 for an event nobody registered for — a counted zero, not an absent figure.
        row.registered_count = counts.get(row.id, 0)
        r = readiness.get(row.id)
        if r:
            row.readiness_verdict = r["verdict"]
            row.readiness_blockers = r["blockers"]
            row.readiness_failing = r["failing"]
    return Page(items=out, total=total, page=page, page_size=page_size)


@router.get("/status-counts")
def event_status_counts(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """How many of the caller's organization's events are in each status, over the WHOLE
    organization (the Events page counters used to count only the first 100 rows it had
    loaded). Every status in EVENT_STATUSES is present, zero included.

    `counts` is the canonical lifecycle. `display_counts` is what the Events page shows:
    Missed counted on its own, and Scheduled meaning upcoming only.

    `total` is how many events GET /events lists with no filter (every non-deleted event
    except archived). It is the number the "All events" card and tab show, so they always
    describe the same events as the unfiltered list (bug #14). Do not rebuild it by summing
    `display_counts`: its derived `upcoming` bucket repeats events counted elsewhere."""
    counts = crud.status_counts(db, user.org_id)
    return {"counts": counts,
            "display_counts": crud.display_status_counts(db, user.org_id),
            "total": crud.listed_total(counts),
            "attention": _attention_counts(db, user.org_id)}


def _attention_counts(db: Session, org_id) -> dict:
    """Upcoming events whose readiness is not yet passed — the Events page's "Needs
    attention" card and banner. Blocked (a REQUIRED check fails) and conditional (only
    recommended checks fail) are counted apart, with the blocked events named so the banner
    can link straight to them."""
    upcoming = list(db.scalars(
        select(Event).where(Event.org_id == org_id, Event.deleted_at.is_(None),
                            Event.status.in_(crud.UPCOMING_STATUSES), ~crud.overdue_clause())
        .order_by(Event.start_time.asc().nulls_last()).limit(200)
    ).all())
    verdicts = ops_svc.readiness_many(db, upcoming)
    blocked = [e for e in upcoming if verdicts[e.id]["verdict"] == "blocked"]
    conditional = [e for e in upcoming if verdicts[e.id]["verdict"] == "conditional"]
    return {
        "blocked": len(blocked),
        "conditional": len(conditional),
        "events": [{"id": str(e.id), "title": e.title or "Untitled event", "verdict": verdicts[e.id]["verdict"],
                    "blockers": verdicts[e.id]["blockers"], "failing": verdicts[e.id]["failing"]}
                   for e in (blocked + conditional)[:5]],
    }


# ── console access (ZST post-login routing) ─────────────────────────────────────────────
#
# Declared BEFORE the "/{event_id}" routes on purpose: FastAPI matches in declaration order,
# and "assignments" would otherwise be parsed as an event_id UUID and 422.
#
# These exist because the browser previously had no way to ASK whether the signed-in user
# actually runs an event. It guessed from the account role instead, which is how a
# "host"-persona account with no assignment ended up in a read-only Producer Console on an
# arbitrary event straight after login.

@router.get("/assignments/mine")
def my_assignments(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Events this user is assigned to, and in what event role.

    Assignment rows only. An org_admin's authority over every event in their organization is
    deliberately not expanded into this list: "events I was put on" is a different question
    from "events I could run", and the console picker wants the first one.
    """
    rows = crud.list_my_assignments(db, user)
    return {
        "items": [
            {
                "event_id": str(entry["event"].id),
                "title": entry["event"].title,
                "status": entry["event"].status,
                "start_time": entry["event"].start_time,
                "roles": entry["roles"],
                "can_host": "host" in entry["roles"],
            }
            for entry in rows
        ],
        # The caller's ACCOUNT role, echoed so a client never has to infer it.
        "account_role": user.role,
    }


@router.get("/{event_id}/assignment")
def my_assignment(event_id: uuid.UUID, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """Does the caller have console access to THIS event, and of what kind?

    404s through _get_event_or_404 when the event is not in the caller's organization, so
    this cannot be used to probe for events elsewhere. The answer is computed by the same
    rule that grants broadcast control on the live socket.
    """
    ev = _get_event_or_404(db, user, event_id)
    return crud.console_access(db, ev, user)


@router.post("", response_model=EventOut, status_code=status.HTTP_201_CREATED)
def create_event(data: EventCreate, background: BackgroundTasks, admin: User = Depends(require_org_admin), db: Session = Depends(get_db)):
    if data.timezone and not crud.is_valid_timezone(data.timezone):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"'{data.timezone}' is not a valid timezone")
    if data.start_time and data.end_time and data.end_time <= data.start_time:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "End time must be after the start time.")
    if data.status == "scheduled":
        if not (data.title and data.title.strip()):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Cannot schedule an event without a title")
        if not data.start_time:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select a start date and time.")
        err = crud.schedule_error(data.start_time)
        if err:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, err)
    err = crud.status_transition_error("draft", data.status, data.title, start_time=data.start_time)
    if err:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, err)
    if data.slug:
        if crud.event_slug_taken(db, admin.org_id, data.slug):
            raise HTTPException(status.HTTP_409_CONFLICT, "An event with that slug already exists")
        slug = data.slug
    elif data.title:
        slug = crud.unique_event_slug(db, admin.org_id, data.title)
    else:
        slug = None
    event = crud.create_event(db, admin.org_id, admin.id, data, slug, actor=admin)
    event_audit.record(db, actor=admin, event=event, action="event.create",
                       meta={"status": event.status})

    # After the response, same as signup's welcome mail — a Resend outage never delays or
    # breaks event creation (send_event_created_email is best-effort and logs its own errors).
    #
    # ZST-EC-001 ORG-012: this is Class B operational mail and is genuinely suppressible, so
    # it asks the central enforcement point rather than reading a boolean. Class A families
    # short-circuit inside that helper and can never reach a preference check.
    if notif_svc.should_send_operational_notification(family="EVT-001",
                                                      org=admin.organization):
        # In the event's own timezone, named (bug report #10) - never the stored UTC instant's
        # bare wall-clock time. Rendered now, from the committed row, by the same helpers every
        # other event email uses; an event with no timezone falls back as event_zone documents.
        background.add_task(
            send_event_created_email,
            admin.email, admin.full_name, event.title,
            event_comms.event_timestamp(event, event.start_time, admin.organization)
            if event.start_time else None,
            event_comms.event_zone_label(event, event.start_time, admin.organization),
            event.status,
        )

    return event


@router.get("/{event_id}", response_model=EventOut)
def get_event(event_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _with_display(db, [_get_event_or_404(db, user, event_id)])[0]


@router.get("/{event_id}/overrun")
def get_event_overrun(event_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, user, event_id)
    return event_overrun.evaluate_event_overrun(ev.end_time)


def registration_gate_required(ev) -> bool:
    """Whether a viewer must identify themselves before this event will hand out a stream.

    ── WHY THIS IS NOT JUST `ev.registration_required` ──────────────────────────────────
    That column defaults to False (models/event.py) and the Create Event form no longer
    sends it, so every event created since has carried False — which made
    `not ev.registration_required` short-circuit the whole gate and let a first-time,
    never-seen visitor straight into a public event's stream. The column is not broken;
    it simply has no way left to be turned on, so leaning on it alone means the gate is
    permanently off.

    The product rule instead: a LINK-SHAREABLE event (public or unlisted) asks who is
    watching. That is a policy read at request time, deliberately not a migration — nobody's
    stored row is rewritten, and an operator who later sets the column True for a private
    event still gets exactly what they asked for.

    Private events are excluded on purpose. They are already gated, and by something
    stronger: an invite token, an access link, or org membership (the `visibility ==
    "private"` refusal below). Adding a name/email form in front of that would ask an
    already-authorized guest to re-identify with data nobody checks.
    """
    return bool(ev.registration_required) or ev.visibility in ("public", "unlisted")


def _credential_identity(user, invited, reg_payload, link_admitted, link_row, link_sub) -> str | None:
    """The watcher's credential-backed identity — user, then registration, then access link,
    the precedence routers/live.py's resolve_ctx family uses — or None for a visitor holding
    none of them."""
    if user:
        return str(user.id)
    if invited and reg_payload:
        return f"guest-{reg_payload['reg']}"
    if link_admitted and link_row:
        # Per browser when the viewer holds a pass, so two people on one family link do not
        # share — and evict each other from — a single LiveKit identity.
        return invitation_links.link_identity(link_row.id, link_sub)
    return None


@router.get("/{event_id}/watch", response_model=WatchOut)
def watch_event(
    event_id: uuid.UUID,
    request: Request,
    response: Response,
    reg: str | None = Query(None, description="Registration access token from POST /register"),
    link: str | None = Query(None, description="Access-link token from POST /access-links"),
    monitor: bool = Query(
        False,
        description="Set by client/src/pages/speaker/Backstage.jsx's return-feed monitor "
                     "only — see services/livekit.py's secondary()/primary() docstring.",
    ),
    client: str | None = Query(
        None, max_length=12,
        description="What the viewer page runs in (web, mobile, embedded), for the Audience "
                    "page's device and player mix. Anything else reads as web.",
    ),
    user: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    """The public viewer page's one read: thin event info, plus a subscribe-only LiveKit
    token while the event is live. Not org-scoped — a signed-out visitor watching a public
    event isn't a member of any org — but a private event requires either org membership
    (or super_admin) OR a valid `reg` token, i.e. the caller was specifically invited via
    POST /invite-viewers (self-serve POST /register refuses private events, so a token here
    always traces back to a host's deliberate invite, never a stranger inviting themselves),
    OR a valid `link` token from a host-generated access link (POST /access-links) — the
    revocable counterpart to a `reg` invite. A valid `link` also counts as a use on that row
    (crud.find_access_link).
    Independently, a registration_required event withholds the stream token until the caller
    is registered (org members always pass; everyone else needs a valid `reg` or `link` token).

    A private event's `reg` token is otherwise a plain 90-day bearer credential — anyone who
    gets the URL (forwarded, screenshotted, ...) could use it. The first browser to present a
    valid one claims the registration row to itself (crud.claim_registration) via an httpOnly
    cookie; every later request for a PRIVATE event must present the matching cookie, or the
    token is treated as not-invited. Not enforced for a merely registration_required PUBLIC
    event — that's capacity/data collection, not a confidentiality boundary, so sharing that
    link isn't the problem this exists to solve.

    A scheduled start_time/end_time also time-boxes the VIEWER link: before start_time or
    after end_time, no stream token goes out even if the host is live — this is deliberately
    independent of `status`, which the host still drives manually (going live early or
    running long past end_time never force-ends their broadcast; it only stops handing new
    viewers a token)."""
    ev = crud.get_event_unscoped(db, event_id)
    if ev is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")

    is_org_member = bool(user and (user.role == "super_admin" or user.org_id == ev.org_id))
    # What a viewer is shown. Archiving is the organization tidying its own list, so an
    # archived event reads to viewers as what it was (an ended event keeps its replay).
    viewer_status = crud.viewer_status_of(ev)
    # Refused attempts feed the Audience page's "Blocked join attempts" (services/audience.py):
    # event, normalized reason and time only. `requester` de-duplicates retries in memory and is
    # never stored; no token, invitation or address is ever written.
    requester = audience_svc.requester(client_ip(request), request.headers.get("user-agent"))
    # An unpublished draft does not exist outside its own organization: same 404 as an event
    # that was never created, so a draft's link reveals nothing (title, time, host).
    if viewer_status == "draft" and not is_org_member:
        audience_svc.record_denial(db, ev, "event_unavailable", requester=requester)
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    reg_payload = decode_registration_payload(reg, ev.id) if reg else None
    invited = reg_payload is not None
    # A link PASS (exchanged from a #link= fragment, see services/invitation_links.py) or a
    # raw link token from an older ?link= URL. Both resolve to the same row.
    link_hit = crud.resolve_access_credential(db, ev.id, link) if link else None
    link_row, link_sub = link_hit if link_hit else (None, None)
    link_admitted = link_row is not None

    claim_rejected = False
    if invited and ev.visibility == "private" and not is_org_member:
        reg_row = crud.get_registration_by_id(db, ev.id, uuid.UUID(reg_payload["reg"]))
        if reg_row is None:
            invited = False
        elif reg_row.claim_token_hash is None:
            raw_claim = crud.claim_registration(db, reg_row)
            # Cloud Run terminates TLS and forwards to this container over plain HTTP, so
            # request.url.scheme alone reads "http" even in production — X-Forwarded-Proto
            # is what actually says the browser connection was HTTPS. Deriving this from
            # settings.APP_URL instead is a trap: this project's local .env often points
            # APP_URL at the deployed prod URL even while running against 127.0.0.1, which
            # would mark the cookie Secure and make the browser silently refuse to ever send
            # it back over plain http — locking out the real invitee on their own next visit.
            secure, samesite = claim_cookie_policy(request)
            response.set_cookie(
                f"zk_claim_{reg_row.id}", raw_claim, httponly=True,
                samesite=samesite, secure=secure, max_age=60 * 60 * 24 * 90,
            )
        elif not crud.claim_matches(reg_row, request.cookies.get(f"zk_claim_{reg_row.id}")):
            invited = False
            claim_rejected = True

    registered = is_org_member or invited or link_admitted

    # A host-invited viewer never meets the registration form, so the page offers its optional
    # Country / Region field once (WatchOut.country_prompt). Self-registered viewers already saw it.
    country_prompt = False
    if invited and not is_org_member:
        try:
            invitee = crud.get_registration_by_id(db, ev.id, uuid.UUID(str(reg_payload.get("reg"))))
        except ValueError:
            invitee = None
        country_prompt = bool(invitee and invitee.invited_by is not None and invitee.country_code is None)

    if ev.visibility == "private" and not is_org_member and not invited and not link_admitted:
        detail = (
            "This invite has already been used on another device — ask the host to resend it"
            if claim_rejected else "This event is private"
        )
        # Why, for the organizer — the viewer still gets the same answer as before.
        reason = ("invite_used_elsewhere" if claim_rejected
                  else "invalid_invite" if reg else "invalid_link" if link else "not_invited")
        audience_svc.record_denial(db, ev, reason, requester=requester)
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail)

    now = datetime.now(timezone.utc)
    not_started = bool(ev.start_time and now < ev.start_time)
    expired = bool(ev.end_time and now > ev.end_time)

    # The SAME helper the producer's Ctx.room and every server-side room-control call
    # use (services/livekit.py::room_for_event) — never a second literal that has to
    # be kept in sync by hand. Producer and viewer join one room by construction.
    room = livekit.room_for_event(ev.id)
    token = url = None
    admission = retry_after = None
    qoe_token = None
    # "degraded" (persisted by services/broadcast.py's sampler/webhook-driven
    # mark_degraded/mark_recovered when the producer's media drops mid-broadcast) still gets
    # a token — a viewer should be able to sit connected and recover automatically once the
    # producer reconnects, same as before the drop, rather than being kicked out to a "not
    # live" state and having to refresh. media_status (below) is what tells the frontend the
    # difference between this and a genuinely healthy "live".
    can_stream = (
        ev.status in ("live", "degraded") and livekit.configured()
        and not not_started and not expired
        and (not registration_gate_required(ev) or registered)
    )
    if can_stream:
        # This identity has to be the SAME string the live moderation socket uses as this
        # visitor's presence identity (services/moderation.py resolve_ctx and friends) —
        # host actions like Promote to Speaker (participant.role), Mute, and Remove all
        # call into services/livekit.py with THAT identity to update/kick the matching
        # LiveKit room participant. A mismatched identity here meant those calls were
        # silently updating (or kicking) a LiveKit participant that didn't exist, so a
        # promoted viewer's own client still held stale (no-publish) permissions and got
        # "insufficient permissions" the moment it tried to publish its mic — the state
        # changed everywhere except the one place (LiveKit) that actually enforces it.
        # Mirrors routers/live.py's own resolve_ctx / resolve_ctx_from_registration /
        # resolve_ctx_from_access_link precedence (user, then reg, then link) exactly
        # (_credential_identity).
        #
        # No credential the live socket would accept either (see live.py's own "Invalid or
        # expired session" refusal) — this viewer can watch/listen but was never going to
        # hold a moderation-socket identity to promote in the first place, so a disposable
        # identity is correct here, not a bug.
        identity = (_credential_identity(user, invited, reg_payload, link_admitted, link_row, link_sub)
                    or f"viewer-{uuid.uuid4()}")
        # monitor=True is Backstage.jsx's own return-feed subscription, requested BY the
        # contributor themselves alongside their own publish connection (services/
        # contributor.py's my_publish_token, identity=ctx.identity=str(user.id) — the exact
        # same string `identity` resolves to here for a signed-in user). Without tagging,
        # both connections share one identity and evict each other (DUPLICATE_IDENTITY —
        # see services/livekit.py's secondary()/primary() docstring). Every other caller of
        # this endpoint (ordinary viewers, guest/link tokens) is untouched — only a
        # contributor watching their own return feed ever sends monitor=True, and only when
        # they're the signed-in user the identity would otherwise collide for.
        token_identity = livekit.secondary(identity, "monitor") if (monitor and user) else identity
        # Capacity protection (services/admission.py). A NEW viewer may be asked to wait
        # while the infrastructure ceiling is reached; anyone already admitted this broadcast
        # is always admitted again, and nothing is ever taken away from a viewer who is
        # watching. Event staff and a contributor's own monitor feed are exempt.
        decision = admission_svc.decide(db, ev.id, identity, exempt=is_org_member or (monitor and bool(user)))
        if decision.admitted:
            admission = "admitted"
            token = livekit.create_stream_token(token_identity, room, False)
            url = livekit.settings.LIVEKIT_URL
            # The viewer is joining the live stream: one audience row per event and viewer
            # (services/audience.py). Staff of the organizing organization are never audience,
            # and the anonymous disposable identity is skipped inside (it cannot be told apart
            # from the next request's).
            if not is_org_member and not monitor:
                audience_svc.record_join(
                    db, ev, identity,
                    registration_id=uuid.UUID(reg_payload["reg"]) if invited and reg_payload else None,
                    user_agent=request.headers.get("user-agent"), client_hint=client,
                    client_ip=client_ip(request), request_headers=dict(request.headers),
                )
                # The same audience — and only it — measures its own playback quality.
                qoe_token = playback_qoe.issue_token(
                    ev.id, "live", identity=identity,
                    registration_id=uuid.UUID(reg_payload["reg"]) if invited and reg_payload else None,
                )
        else:
            admission, retry_after = "waiting", decision.retry_after_seconds
            # Keyed on the viewer, so their automatic retries while waiting are one attempt.
            audience_svc.record_denial(db, ev, "at_capacity",
                                       requester=identity if audience_svc.identified(identity) else requester)

    # Replay: same access rule as the live token (registration_required gates it the same
    # way), but independent of not_started/expired — the whole point of a replay is that it
    # stays watchable after the scheduled window closes.
    #
    # Gated on the audience ReplayEntitlement's publish_state (BRD table 53: "never
    # auto-publish on event end") — until an operator explicitly publishes
    # (routers/commercial.py's publish endpoint, surfaced in pages/admin/Media.jsx),
    # recording_url stays None here even for a fully captured, already-validated file. No
    # row / not "published" both read as "no replay yet" — same as the pre-existing
    # not-recorded case, so this needed no frontend change.
    #
    # ALSO gated on watermark_status == "ready": publish_replay queues the burn but doesn't
    # wait for it (services/delivery.py's shared ticker — a real recording can run hours),
    # so "published" alone isn't enough to serve the file yet. Same "publish now, deliver
    # once ready" split the customer export's /deliveries/{token} page already uses.
    #
    # ALSO gated on the entitlement's own expiry (ZST-EC-001 MED-009). `expires_at` was a
    # stored date that nothing honoured: an expired entitlement kept serving its replay
    # indefinitely. It is an authorization boundary now, which is also what makes the
    # MED-009 "availability expired" notice truthful rather than a claim about a control
    # that did not exist.
    replay_entitlement = commercial_crud.get_replay_entitlement(db, ev.id, scope="audience")
    replay_published = (
        replay_entitlement is not None
        and replay_entitlement.publish_state == "published"
        and replay_entitlement.watermark_status == "ready"
        # Retention (doc Section 14/J): `expires_at` was stored and read by nothing, so a
        # replay whose retention window had lapsed stayed playable forever. Checked live rather
        # than relying only on the maintenance sweep — access must stop on the date it was sold
        # to stop, not on the next time a scheduler happens to run.
        #
        # Both branches fixed this independently. crud's version is the one kept: it also
        # treats an explicit `expired` publish_state as expired and accepts an injectable
        # `now`. services/replay_comms.is_expired now delegates here, so the MED-009 sweep
        # and this live gate can never disagree about a row.
        and not commercial_crud.replay_access_expired(replay_entitlement)
    )

    recording_url = recording_duration = None
    if replay_published and not can_stream and (not ev.registration_required or registered):
        # The watermarked copy is the ONLY thing ever served here — never the original
        # recording.file_url — so every replay a viewer can reach already carries the
        # policy watermark (BRD LE-AC-12). object_exists still guards it: the burn could
        # have completed and then the object gone missing from storage since.
        if livekit.object_exists(replay_entitlement.watermarked_file_key):
            recording_url = livekit.signed_url(replay_entitlement.watermarked_file_key)
            source = db.get(LiveRecording, replay_entitlement.source_recording_id)
            if source and source.started_at and source.stopped_at:
                recording_duration = int(
                    (source.stopped_at - source.started_at).total_seconds() - source.paused_ms / 1000
                )
            # Replay playback quality is measured by the audience exactly as live is, and
            # reported apart from it (services/playback_qoe.py).
            if not is_org_member and not monitor:
                qoe_token = playback_qoe.issue_token(
                    ev.id, "replay",
                    identity=_credential_identity(user, invited, reg_payload, link_admitted, link_row, link_sub),
                    registration_id=uuid.UUID(reg_payload["reg"]) if invited and reg_payload else None,
                )

    # What the ended page may truthfully say about a replay (WatchOut.replay_state). Derived
    # from the same entitlement the gate above reads. "processing" is claimed only for a
    # replay that IS on its way: published and being watermarked, or under automatic
    # validation. A recording awaiting an operator's decision may never be published, so it
    # is "unavailable", not a promise.
    replay_state = replay_until = None
    if viewer_status == "ended":
        ent = replay_entitlement
        if recording_url:
            replay_state, replay_until = "available", ent.expires_at
        elif ent is not None and commercial_crud.replay_access_expired(ent):
            replay_state = "expired"
        elif ent is not None and (
            (ent.publish_state == "published" and ent.watermark_status == "pending")
            or ent.publish_state == "validating"
        ):
            replay_state = "processing"
        else:
            replay_state = "unavailable"

    org_name = ev.organization.name if ev.organization else None
    hosts = crud.list_assignees(db, ev.id, "host")

    # A real, persisted liveness signal — see WatchOut.media_status's own docstring. Reads
    # only Event.status (already up to date via the sampler/webhook, see
    # services/broadcast.py), never calls LiveKit directly here.
    if ev.status == "live":
        media_status = "live"
    elif ev.status == "degraded":
        media_status = "reconnecting"
    elif viewer_status == "ended" or expired:
        media_status = "ended"
    elif not_started:
        media_status = "waiting_for_host"
    else:
        media_status = "unavailable"

    return WatchOut(
        id=ev.id, title=ev.title, description=ev.description, status=viewer_status,
        visibility=ev.visibility, start_time=ev.start_time,
        organization_name=org_name, host_name=hosts[0].full_name if hosts else org_name,
        # Only this event's own organization — the same row org_name comes from.
        organization_logo_url=ev.organization.logo_url if ev.organization else None,
        organization_logo_url_dark=ev.organization.logo_url_dark if ev.organization else None,
        chat_enabled=ev.chat_enabled, qa_enabled=ev.qa_enabled, polls_enabled=ev.polls_enabled,
        # Category no longer decides either of these. The Funeral / Memorial restriction was
        # retired by product decision and removed from crud.event (create/update) and from
        # services/broadcast._seed_settings (go-live) — but these two lines survived, so a
        # memorial event still reported both OFF to every viewer. That was the last place the
        # retired rule was still enforced, and it was enforced on the ONE surface that
        # decides whether the controls render at all.
        #
        # It was also already inconsistent with the server's own enforcement: _seed_settings
        # seeds reactions_enabled from DEFAULT_SETTINGS regardless of category, so
        # moderation._reaction_add would have ACCEPTED a reaction the client had hidden the
        # button for.
        #
        # reactions_enabled has no Event column — it is a live-session setting the host
        # toggles from the console (services/broadcast.DEFAULT_SETTINGS), and the bus value is
        # what moderation._reaction_add actually enforces per reaction. True here matches that
        # default; the host turning it off mid-event is enforced server-side, not by hiding
        # this flag at page load.
        reactions_enabled=True,
        raise_hand_enabled=ev.raise_hand_enabled,
        category=ev.category, end_time=ev.end_time,
        # Both fields report the EFFECTIVE policy, so the client never has to re-derive it
        # (and cannot drift from it): registration_required is what the viewer is actually
        # subject to, and `registered` is this caller's verdict against it.
        registration_required=registration_gate_required(ev),
        registered=registered or not registration_gate_required(ev),
        not_started=not_started, expired=expired,
        livekit_url=url, livekit_token=token, room=room if token else None,
        recording_url=recording_url, recording_duration_seconds=recording_duration,
        media_status=media_status,
        admission=admission, retry_after_seconds=retry_after,
        replay_state=replay_state, replay_available_until=replay_until,
        country_prompt=country_prompt,
        qoe_token=qoe_token,
    )


@router.post("/{event_id}/invitation", response_model=InvitationRedeemed)
def redeem_invitation(
    event_id: uuid.UUID,
    data: InvitationRedeem,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """Exchange the secret from an invitation link's FRAGMENT for the credential the existing
    viewer flow already uses (services/invitation_links.py explains the whole design).

    The viewer page calls this exactly once, on an explicit read of `#invite=` / `#link=`,
    and then removes the fragment from its address bar. The secret is in the POST body and
    in no URL, so it is not in any access log. The answer goes straight back into the
    unchanged flow: the registration token is stored as `reg`, the pass as `link`, and
    GET /watch applies every rule it always has (private-event claim cookie, registration
    gate, time window, capacity).

    Every failure is one 404 with one message. Malformed, wrong event, expired, revoked and
    unknown all look the same, so the endpoint says nothing about which part was wrong."""
    invalid = HTTPException(status.HTTP_404_NOT_FOUND,
                            "This invitation link isn't valid for this event. Ask the host to send it again.")
    ev = crud.get_event_unscoped(db, event_id)
    if ev is None:
        raise invalid
    # Never cached, and nothing on this response may send the page's URL onward.
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    # A refused redemption is one blocked join for the organizer's Audience page — recorded
    # without the secret (services/audience.py). The visitor's answer is unchanged: one 404.
    requester = audience_svc.requester(client_ip(request), request.headers.get("user-agent"))
    if data.kind == "invite":
        reg_id = invitation_links.read_invitation_secret(data.secret, ev.id)
        reg = crud.get_registration_by_id(db, ev.id, reg_id) if reg_id else None
        if reg is None:
            audience_svc.record_denial(db, ev, "invalid_invite", requester=requester)
            raise invalid
        return InvitationRedeemed(credential="reg", token=create_registration_token(reg))
    link = crud.find_access_link(db, ev.id, data.secret)   # counts this open as one use
    if link is None:
        audience_svc.record_denial(db, ev, "invalid_link", requester=requester)
        raise invalid
    return InvitationRedeemed(credential="link", token=invitation_links.mint_link_pass(link))


def _registration_console_url(event_id: uuid.UUID, registration, org=None) -> str:
    """The watch link a registrant is emailed: the opaque invitation secret rides in the
    fragment, never the registration token itself (that one names the registrant's email,
    and a query string is logged and sent as a Referer). See services/invitation_links.py."""
    return invitation_links.invitation_url(
        event_id, invitation_links.mint_invitation_secret(registration), org)


@router.post("/{event_id}/register", response_model=RegistrationOut)
def register_for_event(
    event_id: uuid.UUID,
    data: RegistrationCreate,
    background: BackgroundTasks,
    request: Request,
    db: Session = Depends(get_db),
):
    """Self-serve, anonymous registration — no auth, mirrors watch_event's public reach.
    Two callers use this: the registration_required video gate (RegistrationGate.jsx), and
    an anonymous viewer identifying themselves with name+email to use chat/Q&A/polls on an
    event that doesn't require registration at all (see routers/live.py's `reg` fallback for
    the live socket, which needs one of these rows to exist). Idempotent on email:
    resubmitting the same address never errors, it just re-issues a fresh access token."""
    ev = crud.get_event_unscoped(db, event_id)
    if ev is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    # Registration follows what a viewer is shown (crud.viewer_status_of): an unpublished
    # draft does not exist to them, and a cancelled event takes no new attendees.
    shown = crud.viewer_status_of(ev)
    # Refusals are recorded for the Audience page (services/audience.py) — reason and time
    # only; the requester (address and browser) de-duplicates retries in memory and is never stored.
    requester = audience_svc.requester(client_ip(request), request.headers.get("user-agent"))
    if shown == "draft":
        audience_svc.record_denial(db, ev, "event_unavailable", requester=requester)
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    if shown == "cancelled":
        audience_svc.record_denial(db, ev, "event_cancelled", requester=requester)
        raise HTTPException(status.HTTP_409_CONFLICT, "This event was cancelled")
    if ev.visibility == "private":
        # Self-serve registration must never become a side-door into a private event — that
        # access is host-granted only, via invite_viewers below.
        audience_svc.record_denial(db, ev, "not_invited", requester=requester)
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This event is private — ask the host for an invite")

    # ── NAME-ONLY REGISTRATION ────────────────────────────────────────────────────────────
    # The viewer gate asks for a name and nothing else, so `email` may be absent. It stays
    # REQUIRED in the database: `event_registrations.email` is NOT NULL and carries
    # UNIQUE(event_id, email), which is what makes a re-submission idempotent instead of
    # piling up duplicate rows. Making the column nullable would need a migration AND would
    # quietly destroy that guarantee, because Postgres allows many NULLs in a unique index.
    #
    # So a name-only registration is given a placeholder that CANNOT be delivered to. The
    # `.invalid` TLD is reserved by RFC 2606 for exactly this: it has no DNS, so nothing can
    # accidentally route to it, and a stray address in an export reads as obviously synthetic
    # rather than as somebody's real mailbox.
    #
    # It is random per registration, not derived from the name. Deriving it would make two
    # different people called "Jane Doe" collide on the unique key, and the second would be
    # handed the FIRST one's registration row and access token — an identity bug far worse
    # than the duplicate rows it would save.
    anonymous = data.email is None
    email = f"anon-{uuid.uuid4().hex}@no-email.invalid" if anonymous else data.email

    # Idempotency is keyed on the address, so it only means anything when the viewer supplied
    # one. A placeholder is unique by construction and has nothing to match against.
    if not anonymous:
        existing = crud.get_registration(db, event_id, email)
        if existing is not None:
            # A returning viewer may update their (optional) country; leaving it blank keeps
            # whatever they chose before.
            if data.country and data.country != existing.country_code:
                audience_svc.set_registration_country(db, existing, data.country)
            return RegistrationOut(
                id=existing.id, name=existing.name, email=existing.email,
                token=create_registration_token(existing), country_code=existing.country_code,
            )

    if ev.registration_limit is not None and crud.count_registrations(db, event_id) >= ev.registration_limit:
        audience_svc.record_denial(db, ev, "event_full", requester=requester)
        raise HTTPException(status.HTTP_409_CONFLICT, "This event is full")

    reg = crud.create_registration(db, event_id, data.name, email, country_code=data.country)
    # Only where there is somewhere to send it. Posting a `.invalid` address to the mail
    # provider would bounce every single time, which costs sender reputation and buries real
    # delivery failures in noise.
    if not anonymous:
        background.add_task(
            send_registration_confirmation_email,
            reg.email, reg.name, ev.title or "this event",
            _registration_console_url(ev.id, reg, ev.organization),
        )
    webhooks.enqueue(db, ev.org_id, "registration.created", {
        "event_id": str(ev.id), "registration_id": str(reg.id), "email": reg.email, "name": reg.name,
    })
    return RegistrationOut(id=reg.id, name=reg.name, email=reg.email,
                           token=create_registration_token(reg), country_code=reg.country_code)


@router.put("/{event_id}/registration/country")
def set_registration_country(
    event_id: uuid.UUID,
    data: RegistrationCountryUpdate,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """The holder of a registration token sets or clears their own optional Country / Region
    (an invited viewer never sees the registration form, so the viewer page asks once). Same
    credential rules as GET /watch: the token must be for this event, and a claimed private
    invitation only from the browser that claimed it. Every refusal is the same 404."""
    response.headers["Cache-Control"] = "no-store"
    missing = HTTPException(status.HTTP_404_NOT_FOUND, "Registration not found")
    payload = decode_registration_payload(data.token, event_id)
    if not payload or not payload.get("reg"):
        raise missing
    try:
        reg_id = uuid.UUID(payload["reg"])
    except ValueError:
        raise missing
    reg = crud.get_registration_by_id(db, event_id, reg_id)
    ev = crud.get_event_unscoped(db, event_id)
    if reg is None or ev is None:
        raise missing
    if (ev.visibility == "private" and reg.claim_token_hash is not None
            and not crud.claim_matches(reg, request.cookies.get(f"zk_claim_{reg.id}"))):
        raise missing
    audience_svc.set_registration_country(db, reg, data.country)
    return {"country_code": reg.country_code}


@router.patch("/{event_id}", response_model=EventOut)
def update_event(event_id: uuid.UUID, data: EventUpdate, background: BackgroundTasks,
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, user, event_id)
    _require_edit(db, ev, user, "event.update", "You may only edit events you host")

    fields = data.model_dump(exclude_unset=True)

    if fields.get("slug") and crud.event_slug_taken(db, user.org_id, fields["slug"], exclude_id=ev.id):
        raise HTTPException(status.HTTP_409_CONFLICT, "An event with that slug already exists")

    if "category" in fields:
        fields["risk_tier"] = crud.elevated_risk_tier(fields["category"], ev.risk_tier)

    if fields.get("status"):
        title_after = fields.get("title", ev.title)
        readiness_ready, readiness_reasons = None, None
        target = fields["status"]
        # Every escalation into a production state clears the SAME gate — not just "armed".
        # Previously only "armed" was checked, so published/scheduled -> live (a legal
        # transition) skipped commercial readiness entirely (CF-3).
        if target in commercial_crud.PRODUCTION_EVENT_STATES and target != ev.status:
            evaluation = commercial_crud.golive_readiness(db, ev)
            commercial_crud.audit_golive_decision(db, ev, evaluation, actor=user, target_state=target)
            db.commit()
            readiness_ready, readiness_reasons = evaluation["ready"], evaluation["blocking_reasons"]
            if not readiness_ready:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"Cannot move to '{target}' — " + "; ".join(evaluation["blocking_reasons"]),
                )
        err = crud.status_transition_error(
            ev.status, target, title_after,
            readiness_ready=readiness_ready, readiness_reasons=readiness_reasons,
            start_time=fields.get("start_time", ev.start_time),
        )
        if err:
            event_audit.deny(db, actor=user, event=ev, action="event.status.change",
                             reason=event_audit.REASON_TRANSITION, outcome="rejected",
                             from_status=ev.status, to_status=target)
            raise HTTPException(status.HTTP_400_BAD_REQUEST, err)
    elif ev.status == "scheduled" and "start_time" in fields:
        # Rescheduling a Scheduled event: it stays Scheduled only with a real, future start.
        err = crud.schedule_error(fields["start_time"])
        if err:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, err)

    start = fields.get("start_time", ev.start_time)
    end = fields.get("end_time", ev.end_time)
    if start and end and end <= start:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "end_time must be after start_time")

    # ZST-EC-001 LVE-008 (SEV-1). The window as it stood BEFORE the write, captured here
    # because update_event mutates the row in place. Previously start_time could be changed
    # with no record and no notice whatsoever - the silent mutation this family exists to
    # close. record_change() is a no-op when nothing material moved, so an ordinary save that
    # happens to include the same start_time still sends nothing.
    previous_start, previous_end = ev.start_time, ev.end_time
    previous_zone = ev.timezone
    previous_status = ev.status
    changed = _changed_fields(ev, fields)

    # `actor=user` (from the other side of this merge) attributes the edit in the audit
    # trail; the result is bound because every notice below reports COMMITTED state.
    updated = crud.update_event(db, ev, fields, actor=user)
    if updated.status != previous_status:
        event_audit.record(db, actor=user, event=updated, action="event.status.change",
                           meta={"from_status": previous_status, "to_status": updated.status})
    if changed:
        event_audit.record(db, actor=user, event=updated, action="event.update",
                           meta={"fields": changed})

    change = event_ops.record_change(
        db, updated, previous_start=previous_start, previous_end=previous_end,
        previous_timezone=previous_zone, actor_id=user.id)
    if change is not None:
        event_ops.notify_schedule_change(db, background, updated, change)

    if updated.start_time != previous_start or updated.end_time != previous_end:
        schedule_data = {
            "event_id": str(updated.id),
            "start_time": updated.start_time.isoformat() if updated.start_time else None,
            "end_time": updated.end_time.isoformat() if updated.end_time else None,
            "scheduled_start": updated.start_time.isoformat() if updated.start_time else None,
            "scheduled_end": updated.end_time.isoformat() if updated.end_time else None,
            "overrun": event_overrun.evaluate_event_overrun(updated.end_time),
        }
        background.add_task(bus.publish, updated.id, "broadcast", "event.schedule", schedule_data)

    # ZST-EC-001 LVE-003. is_approved() gates this on a real confirmed state (a SCHEDULED
    # event with a start time, or a CONFIRMED commercial order) - creating or merely
    # publishing an event reaches neither, which is what keeps this distinct from the
    # long-standing "event created" notice.
    event_comms.notify_event_approved(db, background, updated)
    # LVE-009: armed/live are read from the COMMITTED status, so a go-live the backend
    # refused above never reaches this line and never announces "live".
    event_ops.notify_activation(db, background, updated)
    # LVE-011: completion is announced from the committed ended status, and reports where the
    # recording actually is rather than implying it is finished.
    event_closeout.notify_event_ended(db, background, updated)
    # LVE-010, bug report #20: Cancel Event is this PATCH, and nothing told the attendees.
    # Read from the committed status and the status before it, so only a real transition
    # from an announced status into "cancelled" sends, and a repeat save sends nothing.
    event_ops.notify_event_cancelled(db, background, updated, previous_status=previous_status)
    # With the display status: a Missed event rescheduled to a future start comes back
    # "scheduled" in this very response, so no stale Missed badge survives the save.
    return _with_display(db, [updated])[0]


@router.post("/{event_id}/end", response_model=EventOut)
async def end_event(event_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Force-end a live event from the org dashboard — same real teardown delete_event already
    uses (stop recording, close the LiveKit room, publish broadcast.update so every connected
    viewer/host updates immediately), just without also deleting the event. This is the
    guaranteed way out of "live": if a real BroadcastSession exists, _end() drives the normal
    live -> ended transition; if the data is inconsistent (status says live but no session
    exists — e.g. debug/manual writes), the fallback below still forces status to ended rather
    than leaving the event stuck live with no recovery path."""
    ev = _get_event_or_404(db, user, event_id)
    _require_edit(db, ev, user, "event.end", "You may only end events you host")
    if ev.status not in ON_AIR_STATUSES:
        event_audit.deny(db, actor=user, event=ev, action="event.end",
                         reason=event_audit.REASON_NOT_ON_AIR, outcome="rejected", from_status=ev.status)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This event is not live")

    ctx = mod.Ctx(
        event_id=ev.id, org_id=ev.org_id, room=livekit.room_for_event(ev.id),
        user_id=user.id, name=user.full_name or user.email,
        identity=f"host-{user.id}", role=user.role,
        can_moderate=True, can_host=True,
    )
    await broadcast_svc._end(ctx, {}, emergency=True)
    db.refresh(ev)

    if ev.status in ON_AIR_STATUSES and not crud.status_transition_error(ev.status, "ended", ev.title,
                                                                       actor="platform"):
        # No broadcast session answered the teardown above (which records its own
        # live.broadcast.emergency_stop receipt when one does), so the status is forced here and
        # the receipt says so.
        previous = ev.status
        ev = crud.update_event(db, ev, {"status": "ended"})
        event_audit.record(db, actor=user, event=ev, action="event.end",
                           meta={"from_status": previous, "to_status": "ended", "forced": True})
    return ev


# ── Archive (draft / ended / cancelled <-> archived) ─────────────────────────────────────
# Archiving takes an event out of the organization's working list without deleting
# anything: registrations, recordings, replays and analytics are untouched, viewers still
# see what the event was, and Unarchive puts it back exactly where it was.

@router.post("/{event_id}/archive", response_model=EventOut)
def archive_event(event_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, user, event_id)
    _require_edit(db, ev, user, "event.archive", "You may only archive events you host")
    if ev.status == "archived":
        return ev                                  # a second click changes nothing
    err = crud.status_transition_error(ev.status, "archived", ev.title, actor="archive")
    if err:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, err)
    previous = ev.status
    ev = crud.update_event(db, ev, {"status": "archived", "previous_status": ev.status}, actor=user)
    event_audit.record(db, actor=user, event=ev, action="event.archive",
                       meta={"from_status": previous, "to_status": "archived"})
    return ev


@router.post("/{event_id}/unarchive", response_model=EventOut)
def unarchive_event(event_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, user, event_id)
    _require_edit(db, ev, user, "event.unarchive", "You may only unarchive events you host")
    if ev.status != "archived":
        return ev                                  # already restored
    restore = crud.viewer_status_of(ev)            # what it was archived from
    err = crud.status_transition_error("archived", restore, ev.title, actor="archive")
    if err:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, err)
    ev = crud.update_event(db, ev, {"status": restore, "previous_status": None}, actor=user)
    event_audit.record(db, actor=user, event=ev, action="event.unarchive",
                       meta={"from_status": "archived", "to_status": restore})
    return ev


@router.delete("/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_event(event_id: uuid.UUID, admin: User = Depends(require_org_admin), db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, admin, event_id)
    if ev.status in ON_AIR_STATUSES:
        # A soft delete alone would orphan the running broadcast_session at "live" forever —
        # nothing can ever reach it again to end it once the event is gone. Force-end first.
        ctx = mod.Ctx(
            event_id=ev.id, org_id=ev.org_id, room=livekit.room_for_event(ev.id),
            user_id=admin.id, name=admin.full_name or admin.email,
            identity=f"admin-{admin.id}", role=admin.role,
            can_moderate=True, can_host=True,
        )
        await broadcast_svc._end(ctx, {}, emergency=True)
        db.refresh(ev)
    previous = ev.status
    crud.soft_delete_event(db, ev)  # soft delete: retained, excluded from listings
    event_audit.record(db, actor=admin, event=ev, action="event.delete", meta={"from_status": previous})


# ── Assignments (host / speaker) ───────────────────────────────────────────────
# Reads: any member. Writes: org admin. Assignees must be live members of the same org.
# Newly-added assignees (not already holding the role) get a best-effort notification email.

def _list_role(db, user, event_id, role):
    _get_event_or_404(db, user, event_id)  # 404s if the event isn't visible to the caller
    return [_user_out(u) for u in crud.list_assignees(db, event_id, role)]


def _console_url(role: str, event_id: uuid.UUID) -> str:
    base = settings.APP_URL.rstrip("/")
    if role == "host":
        return f"{base}/host/dashboard?event={event_id}"
    if role == "speaker":
        return f"{base}/speaker/backstage?event={event_id}"
    return base


def _set_role(db, admin, event_id, role, user_ids, background: BackgroundTasks):
    ev = _get_event_or_404(db, admin, event_id)
    valid = crud.valid_member_ids(db, admin.org_id, user_ids)
    invalid = [str(u) for u in user_ids if u not in valid]
    if invalid:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"Not members of this organization: {', '.join(invalid)}")
    previous_ids = {u.id for u in crud.list_assignees(db, event_id, role)}
    crud.set_assignees(db, ev, role, user_ids)
    assignees = crud.list_assignees(db, event_id, role)
    current_ids = {u.id for u in assignees}
    if current_ids != previous_ids:
        # Counts, not identities: who is on the team is already on the team page; the receipt
        # records that the team changed, by whom, and by how much.
        event_audit.record(db, actor=admin, event=ev, action="event.team.assign", meta={
            "role": role, "added": len(current_ids - previous_ids),
            "removed": len(previous_ids - current_ids), "total": len(current_ids)})

    org_name = admin.organization.name if admin.organization else None
    event_url = _console_url(role, ev.id)
    # The self-host confirmation states the start in the event's own timezone, named (bug
    # report #10), rendered by the same helpers every other event email uses.
    starts = (event_comms.event_timestamp(ev, ev.start_time, admin.organization)
              if ev.start_time else None)
    zone = event_comms.event_zone_label(ev, ev.start_time, admin.organization)
    # Sent HERE, inside the request, not as BackgroundTasks (BUG-009). Queued after the
    # response, a failure was invisible: _send swallows it into a log line, the UI had already
    # said "created", and on Cloud Run work after the response runs with CPU throttled. Now
    # each newly-added assignee's outcome is returned as `email_sent`, so the console can say
    # which emails did not go out. Bounded: one Resend call per NEWLY added person (10s
    # timeout each), and an unexpected error in one send never stops the others.
    email_sent: dict = {}
    for u in assignees:
        if u.id in previous_ids:
            continue  # already held this role — don't re-notify on every save
        # Self-assignment gets its own words. Identity is decided by the AUTHENTICATED user
        # id and nothing else — not email, not display name, not platform role — because
        # those are either forgeable or not unique.
        #
        # Only the COPY differs. The assignment row is written by crud.set_assignees above
        # and is live the moment it exists for self and other alike: this platform has no
        # pending/accepted state on EventAssignment and no acceptance step for anyone, so
        # there is no second code path here to build or to bypass. The dedup guard above
        # covers both branches equally, which is what keeps it to exactly one mail each.
        try:
            if role == "host" and u.id == admin.id:
                email_sent[u.id] = send_self_host_confirmation_email(
                    u.email, u.full_name, ev.title, org_name, starts, zone, event_url)
            else:
                email_sent[u.id] = send_assignment_email(
                    u.email, u.full_name, ev.title, role, org_name, event_url)
        except Exception:  # noqa: BLE001 - one bad send must not lose the rest, or the save
            log.exception("assignment email to user %s for event %s failed", u.id, ev.id)
            email_sent[u.id] = False

    # ZST-EC-001 LVE-003. Safe to call after ANY assignment save: notify_team compares a
    # signature of (role, user_id) pairs, so a save that changes nobody - or a staff display
    # name being edited elsewhere - produces an identical signature and sends nothing. This
    # is the customer-facing team notice; the per-assignee console mail above is a different
    # audience and stays as it was.
    event_comms.notify_team(db, background, ev)
    out = []
    for u in assignees:
        row = _user_out(u)
        row.email_sent = email_sent.get(u.id)  # None: already assigned, nothing was sent
        out.append(row)
    return out


@router.get("/{event_id}/hosts", response_model=list[AdminUserOut])
def get_hosts(event_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _list_role(db, user, event_id, "host")


@router.patch("/{event_id}/hosts", response_model=list[AdminUserOut])
def set_hosts(event_id: uuid.UUID, data: AssignmentUpdate, background: BackgroundTasks,
              admin: User = Depends(require_org_admin), db: Session = Depends(get_db)):
    return _set_role(db, admin, event_id, "host", data.user_ids, background)


# GET/PATCH /{event_id}/moderators were REMOVED with the moderator role. The PATCH was the
# last remaining writer of EventAssignment(role="moderator") anywhere in the system, so
# deleting it is what makes the retirement real rather than cosmetic. The GET went with it:
# with no writer, it could only ever list grandfathered rows, and a read-only tab offering
# no action is worse than no tab — the cleanup path for those rows is
# retire_moderator_role.py, not a console screen.


@router.get("/{event_id}/speakers", response_model=list[AdminUserOut])
def get_speakers(event_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _list_role(db, user, event_id, "speaker")


@router.patch("/{event_id}/speakers", response_model=list[AdminUserOut])
def set_speakers(event_id: uuid.UUID, data: AssignmentUpdate, background: BackgroundTasks,
                 admin: User = Depends(require_org_admin), db: Session = Depends(get_db)):
    return _set_role(db, admin, event_id, "speaker", data.user_ids, background)


# ── Contributor (speaker) backstage invitations ─────────────────────────────────
# EventAssignment(role="speaker") above is only eligibility. Inviting is a separate,
# repeatable act — its own join window/expiry/consent notice, sent as a REST call (not a
# socket action) because it can happen well before any live socket exists, same reasoning
# as host/speaker assignment above.

def _assigned_speaker_or_404(db, admin, event_id, user_id) -> tuple[Event, User]:
    ev = _get_event_or_404(db, admin, event_id)
    if not crud.is_assigned(db, ev.id, user_id, "speaker"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This user is not assigned as a speaker for this event")
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return ev, user


@router.post("/{event_id}/speakers/{user_id}/invite", response_model=ContributorSessionOut)
def invite_contributor(
    event_id: uuid.UUID, user_id: uuid.UUID, data: ContributorInvite, background: BackgroundTasks,
    admin: User = Depends(require_org_admin), db: Session = Depends(get_db),
):
    """(Re-)send a backstage invitation. Re-inviting resets the session's runtime state
    (consent/preflight/rehearsal) to fresh — see crud.upsert_contributor_invite."""
    ev, user = _assigned_speaker_or_404(db, admin, event_id, user_id)
    session = crud.upsert_contributor_invite(
        db, ev, user, admin.id,
        join_window_start=data.join_window_start, join_window_end=data.join_window_end,
        expires_at=data.expires_at, contribution_method=data.contribution_method,
        consent_notice=data.consent_notice, support_contact=data.support_contact,
    )
    event_audit.record(db, actor=admin, event=ev, action="event.contributor.invite",
                       meta={"kind": "speaker"})
    org_name = admin.organization.name if admin.organization else None
    background.add_task(
        send_contributor_invite_email,
        user.email, user.full_name, ev.title or "this event", org_name,
        _console_url("speaker", ev.id), data.join_window_start, data.join_window_end,
        data.consent_notice,
    )
    return session


@router.get("/{event_id}/speakers/{user_id}/invite", response_model=ContributorSessionOut)
def get_contributor_invite(
    event_id: uuid.UUID, user_id: uuid.UUID,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _get_event_or_404(db, user, event_id)
    session = crud.get_contributor_session(db, event_id, user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No invitation on record for this speaker")
    return session


@router.post("/{event_id}/speakers/{user_id}/revoke", response_model=ContributorSessionOut)
def revoke_contributor_invite(
    event_id: uuid.UUID, user_id: uuid.UUID,
    admin: User = Depends(require_org_admin), db: Session = Depends(get_db),
):
    """Revoke a speaker's backstage access. "Rotate" is deliberately not offered here —
    unlike EventAccessLink, a contributor invite has no bearer token to rotate under
    login-based auth, only an invitation window to close."""
    ev = _get_event_or_404(db, admin, event_id)
    session = crud.get_contributor_session(db, event_id, user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No invitation on record for this speaker")
    out = crud.revoke_contributor_session(db, session)
    event_audit.record(db, actor=admin, event=ev, action="event.contributor.revoke",
                       meta={"kind": "speaker"})
    return out


@router.get("/{event_id}/registrations", response_model=list[RegistrantOut])
def get_registrations(event_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Who has registered for this event — self-serve or host-invited (see `invited_by`).
    Org-scoped like every other event read."""
    _get_event_or_404(db, user, event_id)
    return crud.list_registrations(db, event_id)


@router.get("/{event_id}/feedback", response_model=list[FeedbackOut])
def get_feedback(
    event_id: uuid.UUID,
    role: str | None = Query(None, pattern="^(host|viewer)$"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Feedback submitted through the end-of-event modal a VIEWER sees on leaving (see
    moderation._feedback_submit — the host console no longer collects its own). Same
    org-scoped read as every other event sub-resource — any org member can view it: both
    the host dashboard and the organizer's event page pass role=viewer to see what
    attendees said."""
    _get_event_or_404(db, user, event_id)
    return crud.list_feedback(db, event_id, role=role)


@router.post("/{event_id}/invite-viewers", response_model=list[RegistrationOut])
def invite_viewers(
    event_id: uuid.UUID,
    data: ViewerInviteCreate,
    background: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Host-initiated viewer invites — the access grant for a PRIVATE event (watch_event's
    visibility gate accepts any valid registration token regardless of org membership), and
    for a public/unlisted event just a courtesy email of the watch link. Same permission as
    editing the event: org admin, or the host who owns/is assigned it."""
    ev = _get_event_or_404(db, user, event_id)
    _require_edit(db, ev, user, "event.viewers.invite", "You may only invite viewers to events you host")

    seen = set()
    out = []
    for item in data.invites:
        email = item.email.lower()
        if email in seen:
            continue
        seen.add(email)
        reg = crud.get_registration(db, event_id, email)
        if reg is None:
            reg = crud.create_registration(db, event_id, item.name, email, invited_by=user.id)
            webhooks.enqueue(db, ev.org_id, "registration.created", {
                "event_id": str(ev.id), "registration_id": str(reg.id), "email": reg.email, "name": reg.name,
            })
        token = create_registration_token(reg)
        background.add_task(
            send_viewer_invite_email,
            reg.email, reg.name, ev.title or "this event",
            _registration_console_url(ev.id, reg, ev.organization), user.full_name,
        )
        out.append(RegistrationOut(id=reg.id, name=reg.name, email=reg.email, token=token))
    if out:
        event_audit.record(db, actor=user, event=ev, action="event.viewers.invite", meta={"count": len(out)})
    return out


# ── Access links (revocable, shareable — link-based counterpart to invite-viewers) ────────

def _access_link_url(event_id: uuid.UUID, token: str, org=None) -> str:
    # THE BUG THIS FIXES: this used to read settings.CORS_ORIGINS (a comma-separated list
    # of allowed browser origins, meant for CORS — not a "public URL" setting) instead of
    # settings.APP_URL, which every other email link builder in this app uses
    # (_invite_url, _console_url, _registration_console_url, _base_url in email.py). Since
    # CORS_ORIGINS is commonly left at its dev default of localhost origins, access-link
    # invite emails sent from a real deployment pointed viewers at http://localhost:5173.
    #
    # The secret rides in the FRAGMENT (#link=), never the query string: a browser does not
    # send a fragment on GET, so it never reaches an access log, a proxy or a Referer. The
    # viewer page exchanges it once (POST /events/{id}/invitation). services/invitation_links.py.
    # The organization's active custom domain when it has one (services/public_urls.py).
    return invitation_links.access_link_url(event_id, token, org)


@router.get("/{event_id}/access-links", response_model=list[AccessLinkOut])
def list_access_links(event_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _get_event_or_404(db, user, event_id)
    return crud.list_access_links(db, event_id)


@router.post("/{event_id}/access-links", response_model=AccessLinkIssued, status_code=status.HTTP_201_CREATED)
def create_access_link(
    event_id: uuid.UUID, data: AccessLinkCreate,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    ev = _get_event_or_404(db, user, event_id)
    _require_edit(db, ev, user, "event.access_link.create", "You may only manage access links for events you host")
    link, raw = crud.create_access_link(db, event_id, ev.org_id, user.id, data.label, data.expires_in_days)
    event_audit.record(db, actor=user, event=ev, action="event.access_link.create",
                       meta={"access_link_id": str(link.id), "expires_in_days": data.expires_in_days})
    return AccessLinkIssued(**AccessLinkOut.model_validate(link).model_dump(), url=_access_link_url(event_id, raw, ev.organization))


@router.post("/{event_id}/access-links/{link_id}/rotate", response_model=AccessLinkIssued)
def rotate_access_link(
    event_id: uuid.UUID, link_id: uuid.UUID, data: AccessLinkCreate,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    ev = _get_event_or_404(db, user, event_id)
    _require_edit(db, ev, user, "event.access_link.rotate", "You may only manage access links for events you host")
    link = crud.get_access_link(db, event_id, link_id)
    if link is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Access link not found")
    link, raw = crud.rotate_access_link(db, link, data.expires_in_days)
    event_audit.record(db, actor=user, event=ev, action="event.access_link.rotate",
                       meta={"access_link_id": str(link.id), "expires_in_days": data.expires_in_days})
    return AccessLinkIssued(**AccessLinkOut.model_validate(link).model_dump(), url=_access_link_url(event_id, raw, ev.organization))


@router.post("/{event_id}/access-links/{link_id}/revoke", response_model=AccessLinkOut)
def revoke_access_link(
    event_id: uuid.UUID, link_id: uuid.UUID,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    ev = _get_event_or_404(db, user, event_id)
    _require_edit(db, ev, user, "event.access_link.revoke", "You may only manage access links for events you host")
    link = crud.get_access_link(db, event_id, link_id)
    if link is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Access link not found")
    out = crud.revoke_access_link(db, link)
    event_audit.record(db, actor=user, event=ev, action="event.access_link.revoke",
                       meta={"access_link_id": str(link.id)})
    webhooks.enqueue(db, ev.org_id, "access_link.revoked", {
        "event_id": str(ev.id), "access_link_id": str(link.id), "label": link.label,
    })
    return out


@router.delete("/{event_id}/access-links/{link_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_access_link(
    event_id: uuid.UUID, link_id: uuid.UUID,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    ev = _get_event_or_404(db, user, event_id)
    _require_edit(db, ev, user, "event.access_link.delete", "You may only manage access links for events you host")
    link = crud.get_access_link(db, event_id, link_id)
    if link is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Access link not found")
    link_id_str = str(link.id)
    crud.delete_access_link(db, link)
    event_audit.record(db, actor=user, event=ev, action="event.access_link.delete",
                       meta={"access_link_id": link_id_str})

# ── Event intake / planning / rehearsal (ZST-EC-001 LVE-002 / LVE-004 / LVE-005) ────────
# Every route commits authoritative state FIRST and only then queues a notice, so a Resend
# outage can never undo an intake completion, a planning decision or a rehearsal outcome.

@router.post("/{event_id}/intake", status_code=status.HTTP_201_CREATED)
def open_event_intake(event_id: uuid.UUID, data: IntakeOpen, background: BackgroundTasks,
                      admin: User = Depends(require_org_admin),
                      db: Session = Depends(get_db)):
    """Open the intake for an event."""
    ev = _get_event_or_404(db, admin, event_id)
    intake = event_planning.open_intake(db, ev, owner_id=data.owner_id, due_at=data.due_at)
    event_planning.notify_opened(db, background, intake)
    return {"id": str(intake.id), "status": intake.status, "due_at": intake.due_at,
            "outstanding_sections": intake.outstanding_sections or []}


@router.get("/{event_id}/intake")
def get_event_intake(event_id: uuid.UUID, user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, user, event_id)
    intake = db.scalar(select(EventIntake).where(EventIntake.event_id == ev.id))
    if intake is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No intake has been opened")
    return {"id": str(intake.id), "status": intake.status, "due_at": intake.due_at,
            "completed_at": intake.completed_at,
            "outstanding_sections": event_planning.validate(db, ev)}


@router.post("/{event_id}/intake/complete")
def complete_event_intake(event_id: uuid.UUID, background: BackgroundTasks,
                          admin: User = Depends(require_org_admin),
                          db: Session = Depends(get_db)):
    """Complete an intake. Refused while validation still finds anything missing."""
    ev = _get_event_or_404(db, admin, event_id)
    intake = db.scalar(select(EventIntake).where(EventIntake.event_id == ev.id))
    if intake is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No intake has been opened")
    if not event_planning.complete(db, intake, ev):
        # The intake is now authoritatively INCOMPLETE, so the notice describes committed
        # state. Returned as a response carrying the background tasks: raising here would
        # build a fresh response and silently discard them.
        event_planning.notify_incomplete(db, background, intake)
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": "Required information is still missing",
                     "outstanding_sections": intake.outstanding_sections or []},
            background=background)
    event_planning.notify_completed(db, background, intake)
    event_audit.record(db, actor=admin, event=ev, action="event.intake.complete")
    return {"status": intake.status, "completed_at": intake.completed_at}


@router.post("/{event_id}/intake/reopen")
def reopen_event_intake(event_id: uuid.UUID, data: IntakeReopen, background: BackgroundTasks,
                        admin: User = Depends(require_org_admin),
                        db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, admin, event_id)
    intake = db.scalar(select(EventIntake).where(EventIntake.event_id == ev.id))
    if intake is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No intake has been opened")
    if not event_planning.reopen(db, intake, sections=data.sections, reason=data.reason,
                                 actor_id=admin.id, due_at=data.due_at):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"Unknown sections. Expected any of {list(INTAKE_SECTIONS)}")
    event_planning.notify_reopened(db, background, intake)
    return {"status": intake.status, "outstanding_sections": intake.outstanding_sections}


@router.get("/{event_id}/planning")
def get_event_planning(event_id: uuid.UUID, user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    """Re-evaluate and return every planning category."""
    ev = _get_event_or_404(db, user, event_id)
    event_planning.evaluate(db, ev)
    return [{"category": r.category, "status": r.status, "blocking": r.blocking,
             "due_at": r.due_at, "assigned_to": str(r.assigned_to) if r.assigned_to else None,
             "outstanding": r.outstanding or []}
            for r in event_planning.requirements(db, ev)]


@router.post("/{event_id}/planning/notify")
def notify_event_planning(event_id: uuid.UUID, background: BackgroundTasks,
                          admin: User = Depends(require_org_admin),
                          db: Session = Depends(get_db)):
    """Re-evaluate, then notify each outstanding action's own assigned owner."""
    ev = _get_event_or_404(db, admin, event_id)
    return {"notified": event_planning.sweep_planning(db, ev, background)}


@router.patch("/{event_id}/planning/{category}")
def update_event_planning(event_id: uuid.UUID, category: str, data: PlanningUpdate,
                          admin: User = Depends(require_org_admin),
                          db: Session = Depends(get_db)):
    """Record an operator decision on one planning category.

    Only the attested-only categories accept a status directly. The three evaluated ones are
    recomputed from committed state, so accepting an asserted status for them would let a
    click override the facts.
    """
    ev = _get_event_or_404(db, admin, event_id)
    rows = {r.category: r for r in event_planning.requirements(db, ev)}
    row = rows.get(category)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            f"Unknown planning category. Expected one of {list(rows)}")
    if data.assigned_to is not None:
        row.assigned_to = data.assigned_to
    if data.due_at is not None:
        row.due_at = data.due_at
    if data.blocking is not None:
        row.blocking = data.blocking
    db.commit()
    if data.status is not None:
        if category not in event_planning.ATTESTED_ONLY:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"'{category}' is evaluated from committed event state and cannot be set "
                f"directly. Change the underlying event configuration instead.")
        if not event_planning.attest(db, row, status=data.status,
                                     outstanding=data.outstanding):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown status")
    event_audit.record(db, actor=admin, event=ev, action="event.planning.update",
                       meta={"category": row.category, "status": row.status})
    return {"category": row.category, "status": row.status, "blocking": row.blocking,
            "due_at": row.due_at, "outstanding": row.outstanding or []}


@router.post("/{event_id}/rehearsals", status_code=status.HTTP_201_CREATED)
def schedule_event_rehearsal(event_id: uuid.UUID, data: RehearsalCreate,
                             background: BackgroundTasks,
                             admin: User = Depends(require_org_admin),
                             db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, admin, event_id)
    rehearsal = event_planning.schedule(db, ev, scheduled_at=data.scheduled_at,
                                        purpose=data.purpose, actor_id=admin.id)
    event_planning.notify_scheduled(db, background, rehearsal)
    return {"id": str(rehearsal.id), "status": rehearsal.status,
            "scheduled_at": rehearsal.scheduled_at, "timezone": rehearsal.timezone_name}


@router.get("/{event_id}/rehearsals")
def list_event_rehearsals(event_id: uuid.UUID, user: User = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, user, event_id)
    rows = db.scalars(
        select(EventRehearsal).where(EventRehearsal.event_id == ev.id)
        .order_by(EventRehearsal.created_at.desc())).all()
    return [{"id": str(r.id), "status": r.status, "scheduled_at": r.scheduled_at,
             "timezone": r.timezone_name, "completed_at": r.completed_at,
             "repeat_required": r.repeat_required,
             "outstanding_issues": r.outstanding_issues or []} for r in rows]


@router.post("/{event_id}/rehearsals/{rehearsal_id}/outcome")
def record_rehearsal_outcome(event_id: uuid.UUID, rehearsal_id: uuid.UUID,
                             data: RehearsalOutcome, background: BackgroundTasks,
                             admin: User = Depends(require_org_admin),
                             db: Session = Depends(get_db)):
    """Record a real rehearsal outcome.

    Needs Repeat is reachable ONLY from here - an authorized operator recording it - which is
    what stops that escalation from being derived from a guess.
    """
    ev = _get_event_or_404(db, admin, event_id)
    rehearsal = db.get(EventRehearsal, rehearsal_id)
    if rehearsal is None or rehearsal.event_id != ev.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rehearsal not found")
    if rehearsal.status != "scheduled":
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"This rehearsal is already {rehearsal.status}")
    result = event_planning.complete_rehearsal(
        db, rehearsal, validated=data.validated, outstanding=data.outstanding,
        repeat_required=data.repeat_required, repeat_reason=data.repeat_reason,
        next_at=data.next_rehearsal_at, outcome=data.outcome)
    event_audit.record(db, actor=admin, event=ev, action="event.rehearsal.outcome",
                       meta={"status": result})
    if result == "needs_repeat":
        event_planning.notify_needs_repeat(db, background, rehearsal)
    else:
        event_planning.notify_completed_rehearsal(db, background, rehearsal)
    return {"status": result, "completed_at": rehearsal.completed_at}


# ── Event brief / incidents / post-event report (LVE-007 / LVE-010 / LVE-012) ───────────
# State is committed first, then a notice is queued, so a Resend outage can never roll back
# a brief approval, an incident transition or a report.

@router.post("/{event_id}/briefs", status_code=status.HTTP_201_CREATED)
def create_event_brief(event_id: uuid.UUID, admin: User = Depends(require_org_admin),
                       db: Session = Depends(get_db)):
    """Open a new DRAFT event-day brief. A draft communicates nothing."""
    ev = _get_event_or_404(db, admin, event_id)
    brief = event_closeout.create_brief(db, ev, actor_id=admin.id)
    return {"id": str(brief.id), "version": brief.version, "status": brief.status}


@router.get("/{event_id}/briefs")
def list_event_briefs(event_id: uuid.UUID, user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, user, event_id)
    rows = db.scalars(
        select(EventBrief).where(EventBrief.event_id == ev.id)
        .order_by(EventBrief.version.desc())).all()
    return [{"id": str(b.id), "version": b.version, "status": b.status,
             "approved_at": b.approved_at, "superseded_at": b.superseded_at,
             "content": b.content or {}} for b in rows]


@router.post("/{event_id}/briefs/{brief_id}/approve")
def approve_event_brief(event_id: uuid.UUID, brief_id: uuid.UUID,
                        background: BackgroundTasks,
                        admin: User = Depends(require_org_admin),
                        db: Session = Depends(get_db)):
    """Approve one version. Any previously approved version becomes SUPERSEDED."""
    ev = _get_event_or_404(db, admin, event_id)
    brief = db.get(EventBrief, brief_id)
    if brief is None or brief.event_id != ev.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Brief not found")
    if not event_closeout.approve_brief(db, ev, brief, actor_id=admin.id):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"A brief in status '{brief.status}' cannot be approved")
    event_audit.record(db, actor=admin, event=ev, action="event.brief.approve",
                       meta={"version": brief.version})
    event_closeout.notify_brief_approved(db, background, brief)
    return {"id": str(brief.id), "version": brief.version, "status": brief.status,
            "approved_at": brief.approved_at}


@router.post("/{event_id}/incidents")
def open_event_incident(event_id: uuid.UUID, data: IncidentStateIn,
                        background: BackgroundTasks,
                        admin: User = Depends(require_org_admin),
                        db: Session = Depends(get_db)):
    """Record a DELAYED or TEMPORARY_HOLD interruption.

    A next-update time is stored only when the caller supplies one, which is what lets the
    message promise an update exactly when somebody actually committed to it.
    """
    ev = _get_event_or_404(db, admin, event_id)
    incident = event_ops.open_incident(
        db, ev, state=data.state, reason_category=data.reason_category,
        summary=data.summary, next_update_at=data.next_update_at, actor_id=admin.id)
    if incident is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "state must be 'delayed' or 'temporary_hold' and reason_category must be one of "
            f"{list(INCIDENT_REASON_CATEGORIES)}")
    event_audit.record(db, actor=admin, event=ev, action="event.incident.open", meta={
        "state": incident.operational_state, "reason_category": incident.reason_category})
    event_ops.notify_incident(db, background, ev, incident)
    return {"id": str(incident.id), "operational_state": incident.operational_state,
            "next_update_at": incident.next_update_at}


@router.post("/{event_id}/incidents/{incident_id}/resume")
def resume_event_incident(event_id: uuid.UUID, incident_id: uuid.UUID,
                          background: BackgroundTasks,
                          admin: User = Depends(require_org_admin),
                          db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, admin, event_id)
    incident = db.get(EventIncident, incident_id)
    if incident is None or incident.event_id != ev.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Incident not found")
    if not event_ops.resume_incident(db, incident):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"An incident in state '{incident.operational_state}' cannot resume")
    event_audit.record(db, actor=admin, event=ev, action="event.incident.resume",
                       meta={"state": incident.operational_state})
    event_ops.notify_incident(db, background, ev, incident)
    return {"operational_state": incident.operational_state, "resumed_at": incident.resumed_at}


@router.post("/{event_id}/incidents/{incident_id}/cancel")
def cancel_event_incident(event_id: uuid.UUID, incident_id: uuid.UUID, data: IncidentCancelIn,
                          background: BackgroundTasks,
                          admin: User = Depends(require_org_admin),
                          db: Session = Depends(get_db)):
    """Record a cancellation.

    Refused unless the EVENT itself is authoritatively `cancelled`. This is the guard that
    stops a broadcast ending, a producer disconnecting or a room closing from ever reaching a
    customer as "your event was canceled".
    """
    ev = _get_event_or_404(db, admin, event_id)
    incident = db.get(EventIncident, incident_id)
    if incident is None or incident.event_id != ev.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Incident not found")
    if not event_ops.cancel_incident(db, ev, incident,
                                     reason_category=data.reason_category,
                                     summary=data.summary):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Cancellation requires the event itself to be cancelled first, and a valid "
            f"reason category from {list(INCIDENT_REASON_CATEGORIES)}")
    event_audit.record(db, actor=admin, event=ev, action="event.incident.cancel",
                       meta={"state": incident.operational_state})
    event_ops.notify_incident(db, background, ev, incident)
    return {"operational_state": incident.operational_state,
            "canceled_at": incident.canceled_at}


@router.post("/{event_id}/report", status_code=status.HTTP_202_ACCEPTED)
def generate_post_event_report(event_id: uuid.UUID, background: BackgroundTasks,
                               admin: User = Depends(require_org_admin),
                               db: Session = Depends(get_db)):
    """Generate a post-event report from the existing EventReport generator."""
    ev = _get_event_or_404(db, admin, event_id)
    row = event_closeout.open_report(db, ev, actor=admin)
    event_closeout.generate(db, ev, row, actor=admin)
    event_closeout.notify_report(db, background, ev, row)
    return {"id": str(row.id), "version": row.report_version, "status": row.status,
            "privacy_suppression_applied": row.privacy_suppression_applied}


@router.post("/{event_id}/report/{report_id}/close")
def close_event_record(event_id: uuid.UUID, report_id: uuid.UUID,
                       background: BackgroundTasks,
                       admin: User = Depends(require_org_admin),
                       db: Session = Depends(get_db)):
    """Close the operational record. Never claims erasure - see the message footer."""
    ev = _get_event_or_404(db, admin, event_id)
    row = db.get(PostEventReport, report_id)
    if row is None or row.event_id != ev.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Report not found")
    if not event_closeout.notify_record_closed(db, background, ev, row):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "The record can only be closed once a report is ready")
    return {"closed": True, "retention": event_closeout.retention_position(db, ev)}


# ── Event contributors (ZST-EC-001 CON-001 .. CON-005) ─────────────────────────────────
# Authorization is committed BEFORE any notice is queued, so a Resend outage can never undo
# a grant, an acceptance, a revocation, a technical-check result or a session close.
#
# These endpoints are DISTINCT from the host/moderator/speaker assignment endpoints above.
# Those still require organization membership (crud.valid_member_ids) and are unchanged; a
# contributor grant deliberately does not, which is the whole point of it existing.

@router.post("/{event_id}/contributors", status_code=status.HTTP_201_CREATED)
def invite_contributor(event_id: uuid.UUID, data: ContributorInvite,
                       background: BackgroundTasks,
                       admin: User = Depends(require_org_admin),
                       db: Session = Depends(get_db)):
    """Invite a contributor by EMAIL.

    The invitee needs no platform account and no organization membership. Nothing here
    creates a user or writes User.org_id / User.role - holding a grant confers access to this
    one event and nothing else.
    """
    ev = _get_event_or_404(db, admin, event_id)
    grant, raw = contributor_access.invite(
        db, ev, email=data.email, role=data.role, invited_by=admin.id,
        display_name=data.display_name, expires_at=data.expires_at,
        technical_check_required=data.technical_check_required,
        rehearsal_required=data.rehearsal_required)
    if grant is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"A valid email and a role from {list(CONTRIBUTOR_ROLES)} are required")
    event_audit.record(db, actor=admin, event=ev, action="event.contributor.invite",
                       meta={"kind": "guest", "role": grant.role})
    contributor_access.notify_invited(db, background, grant, raw)
    return {"id": str(grant.id), "email": grant.email, "role": grant.role,
            "status": grant.status, "expires_at": grant.expires_at,
            "external": grant.user_id is None}


@router.get("/{event_id}/contributors")
def list_contributors(event_id: uuid.UUID, user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    ev = _get_event_or_404(db, user, event_id)
    rows = db.scalars(
        select(EventContributorGrant).where(EventContributorGrant.event_id == ev.id)
        .order_by(EventContributorGrant.created_at)).all()
    return [{"id": str(g.id), "email": g.email, "display_name": g.display_name,
             "role": g.role, "status": g.status, "external": g.user_id is None,
             "technical_check_required": g.technical_check_required,
             "rehearsal_required": g.rehearsal_required,
             "access_window_start": g.access_window_start,
             "access_window_end": g.access_window_end,
             "outstanding": contributor_access.outstanding_actions(db, g)} for g in rows]


@router.post("/{event_id}/contributors/{grant_id}/revoke")
def revoke_contributor(event_id: uuid.UUID, grant_id: uuid.UUID, data: ContributorRevoke,
                       background: BackgroundTasks,
                       admin: User = Depends(require_org_admin),
                       db: Session = Depends(get_db)):
    """Withdraw contributor authorization.

    Revocation invalidates every unconsumed token and closes any open backstage session, so
    an old personal link stops working immediately rather than merely being unadvertised.
    """
    ev = _get_event_or_404(db, admin, event_id)
    grant = db.get(EventContributorGrant, grant_id)
    if grant is None or grant.event_id != ev.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Contributor grant not found")
    if not contributor_access.revoke(db, grant, actor_id=admin.id, reason=data.reason):
        raise HTTPException(status.HTTP_409_CONFLICT, "This grant is already revoked")
    event_audit.record(db, actor=admin, event=ev, action="event.contributor.revoke",
                       meta={"kind": "guest", "role": grant.role})
    contributor_access.notify_revoked(db, background, grant)
    return {"status": grant.status, "revoked_at": grant.revoked_at}


@router.post("/{event_id}/contributors/accept")
def accept_contributor_invitation(event_id: uuid.UUID, data: ContributorAccept,
                                  background: BackgroundTasks,
                                  request: Request,
                                  db: Session = Depends(get_db)):
    """Accept a contributor invitation using the personal token from the invitation email.

    Deliberately UNAUTHENTICATED: an external contributor has no account to sign in with, so
    requiring one would reintroduce the membership coupling this family removes. The token is
    the credential - purpose-bound, hashed at rest, and expiring.
    """
    grant, error = contributor_access.exchange(
        db, data.token, purpose=TOKEN_PURPOSE_INVITATION)
    if grant is None or grant.event_id != event_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, error or "This link is not valid.")
    ok, reason = contributor_access.accept(db, grant)
    if not ok:
        raise HTTPException(status.HTTP_409_CONFLICT, reason or "Cannot accept.")
    contributor_access.notify_accepted(db, background, grant)
    return {"status": grant.status, "role": grant.role,
            "event_id": str(grant.event_id),
            "technical_check_required": grant.technical_check_required}


@router.post("/{event_id}/contributors/join")
def contributor_join(event_id: uuid.UUID, data: ContributorAccept, request: Request,
                     db: Session = Depends(get_db)):
    """Exchange a personal backstage link for a short-lived media credential.

    This is the only path that mints a LiveKit token for a contributor, and it runs AFTER
    token validation, grant authorization and access-window enforcement. The media credential
    is returned over HTTPS here - it is never placed in an email or a URL.
    """
    signed_in = None
    token_header = request.headers.get("authorization", "")
    if token_header.lower().startswith("bearer "):
        # Best-effort identity for binding. Absent is fine for an external contributor; when
        # the grant HAS a user_id, exchange() refuses a mismatch.
        try:
            from ..security import ALGORITHM
            from jose import jwt

            claims = jwt.decode(token_header.split(" ", 1)[1], settings.SECRET_KEY,
                                algorithms=[ALGORITHM])
            signed_in = claims.get("sub")
        except Exception:  # noqa: BLE001 - an unreadable token is simply no identity
            signed_in = None

    grant, error = contributor_access.exchange(
        db, data.token, purpose=TOKEN_PURPOSE_EVENT_ACCESS, signed_in_user_id=signed_in)
    if grant is None or grant.event_id != event_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, error or "This link is not valid.")
    credential = contributor_access.issue_media_credential(db, grant)
    if credential is None:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "Backstage access is not open for this event right now.")
    return {"role": grant.role, "event_id": str(grant.event_id), **credential}


@router.post("/{event_id}/contributors/{grant_id}/technical-check")
def submit_contributor_technical_check(event_id: uuid.UUID, grant_id: uuid.UUID,
                                       data: TechnicalCheckIn,
                                       background: BackgroundTasks,
                                       db: Session = Depends(get_db)):
    """Record a REAL browser preflight result against the governed lifecycle.

    The booleans come from the contributor's own device, in the same shape
    services/contributor._preflight_result already produces. Nothing is inferred: a
    capability the browser did not confirm is reported as needing attention.
    """
    ev = db.get(Event, event_id)
    grant = db.get(EventContributorGrant, grant_id)
    if ev is None or grant is None or grant.event_id != ev.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Contributor grant not found")
    if grant.status != "accepted":
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "Accept the contributor invitation first")
    check = contributor_access.apply_preflight(db, grant, data.model_dump())
    if check is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No results supplied")
    contributor_access.notify_technical_check(db, background, grant, check)
    return {"status": check.status,
            "failure_categories": check.failure_categories or [],
            "network_test_supported": NETWORK_TEST_SUPPORTED}


@router.post("/{event_id}/contributors/{grant_id}/session/end")
def end_contributor_session(event_id: uuid.UUID, grant_id: uuid.UUID,
                            data: SessionEndIn, background: BackgroundTasks,
                            admin: User = Depends(require_org_admin),
                            db: Session = Depends(get_db)):
    """Close a backstage session authoritatively.

    A transient websocket drop does NOT come here - services/contributor.mark_disconnected
    only writes last_disconnected_at, which is not an ending and produces no message.
    """
    ev = _get_event_or_404(db, admin, event_id)
    grant = db.get(EventContributorGrant, grant_id)
    if grant is None or grant.event_id != ev.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Contributor grant not found")
    session = contributor_access._session_for(db, grant)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "This contributor has no backstage session")
    if not contributor_access.end_session(db, session, reason=data.reason):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Session already ended, or reason not one of {list(SESSION_END_REASONS)}")
    contributor_access.notify_session_ended(db, background, grant, session)
    return {"ended_at": session.ended_at, "end_reason": session.end_reason}
