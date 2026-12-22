"""Event intelligence tools (P1): overview, configuration, readiness, audience access.

Readiness is computed by the platform's readiness service functions (services/ops gate
results + commercial readiness), never by Guide: "The readiness service, not the model, owns
the final state" (§6.2) and "Guide may explain blockers. It cannot convert Conditional to
Ready" (§6.5). Endpoints with side effects (the commercial readiness GET notifies; the
planning GET writes) are bypassed in favour of the pure functions underneath them.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models.audience import JoinDenial
from app.models.event import Event, EventAccessLink, EventRegistration
from app.models.event_planning import EventIntake, EventPlanningRequirement, EventRehearsal
from app.models.live import BroadcastSession
from app.models.platform_ops import GovernanceRecord
from app.services import ops as ops_svc
from app.services import org as org_svc

from ..policy import Actor, is_org_admin
from ..sources import Source, iso, now
from .base import (
    ToolContext, ToolResult, nav, notice, readiness_card, register, row, status_card,
)

ON_AIR = ("live", "degraded")
VERDICT_STATE = {"passed": ("ready", "READY"), "conditional": ("conditional", "CONDITIONAL"),
                 "blocked": ("blocked", "BLOCKED")}
VISIBILITY_TEXT = {
    "public": "Public — anyone with the event page can register and watch.",
    "unlisted": "Unlisted — not listed anywhere; people with the link can register and watch.",
    "private": "Private — only invited people, holders of an access link, or members of your "
               "organization can watch.",
}


def event_href(actor: Actor, event) -> str:
    """The authoritative surface for this event for this role (never an execution link)."""
    if is_org_admin(actor.user):
        return f"/organization/events/{event.id}"
    return f"/host/dashboard?event={event.id}"


def _event_source(event) -> Source:
    return Source(id=f"event:{event.id}", label="Event configuration",
                  source_class="authoritative", owner="Events service",
                  updated_at=event.updated_at or event.created_at)


def _fmt_when(dt, tz: str | None) -> str:
    if dt is None:
        return "No start time scheduled"
    from zoneinfo import ZoneInfo
    try:
        local = dt.astimezone(ZoneInfo(tz)) if tz else dt
    except Exception:
        local = dt
    return local.strftime("%a %d %b %Y, %H:%M ") + (tz or "UTC")


# ── Organization overview ────────────────────────────────────────────────────────────

@register(id="org.overview", title="Upcoming events and readiness", owner="Organization service",
          risk="R0", capability="event_analysis")
def org_overview(db: Session, actor: Actor, ctx: ToolContext) -> ToolResult:
    from .. import platform_scope
    if platform_scope.in_scope(actor, ctx.route):
        return platform_scope.overview(db, actor, ctx)
    upcoming = org_svc.upcoming_events(db, actor.org_id, include_test=True, limit=40)
    # Hosts see the events they created or are assigned to, never the whole tenant's list.
    scoped, admin = _scoped_events(db, actor)
    mine = None if admin else set(db.scalars(scoped.with_only_columns(Event.id)).all())
    if mine is not None:
        upcoming = [e for e in upcoming if uuid.UUID(str(e["id"])) in mine]
    upcoming = upcoming[:8]
    live_q = select(func.count(BroadcastSession.id)).where(
        BroadcastSession.org_id == actor.org_id,
        BroadcastSession.status.in_(("live", "paused")))
    if mine is not None:
        live_q = live_q.where(BroadcastSession.event_id.in_(mine))
    live = db.scalar(live_q) or 0
    src = Source(id="org:readiness", label="Upcoming-event readiness",
                 source_class="authoritative", owner="Readiness service", updated_at=now())
    state_map = {"passed": "ready", "conditional": "conditional", "blocked": "blocked",
                 "in_progress": "review", "not_started": "review"}
    rows = [row(e["title"], state_map.get(e.get("readiness_state"), "unknown"),
                detail=f"{_fmt_when(e['start_time'], e.get('timezone'))} · "
                       f"{(e.get('readiness_state') or 'unknown').replace('_', ' ')}")
            for e in upcoming]
    blocks = [status_card("Upcoming events", rows or [row("No upcoming events", "info")], [src],
                          subtitle=f"{live} live session(s) right now")]
    needs = [e for e in upcoming if e.get("readiness_state") in ("blocked", "conditional")]
    if needs:
        blocks.append(notice("warning", f"{len(needs)} upcoming event(s) need readiness "
                                        "attention: " + ", ".join(e["title"] for e in needs[:3]),
                             rule="Readiness service"))
    live_titles_q = select(Event.title).join(
        BroadcastSession, BroadcastSession.event_id == Event.id).where(
        BroadcastSession.org_id == actor.org_id,
        BroadcastSession.status.in_(("live", "paused"))).distinct()
    if mine is not None:
        live_titles_q = live_titles_q.where(Event.id.in_(mine))
    live_titles = db.scalars(live_titles_q).all()
    live_note = (f"Live now: {', '.join(t or 'Untitled event' for t in live_titles[:5])}. "
                 if live_titles else "")
    setup = [e for e in upcoming if e.get("readiness_state") in ("not_started", "in_progress")]
    summary = live_note + f"You have {len(upcoming)} upcoming event(s)"
    if upcoming:
        # Name them: "what is my next event?" and "anything this week?" are answered by the
        # events themselves, not by a count.
        listed = "; ".join(f"{e['title']} ({_fmt_when(e['start_time'], e.get('timezone'))})"
                           for e in upcoming[:3])
        summary += f": {listed}" + (f" and {len(upcoming) - 3} more" if len(upcoming) > 3 else "")
        if needs:
            summary += (f". {len(needs)} needs readiness attention." if len(needs) == 1
                        else f". {len(needs)} need readiness attention.")
        elif setup:
            summary += (f". {len(setup)} still needs setup before it is ready." if len(setup) == 1
                        else f". {len(setup)} still need setup before they are ready.")
        else:
            summary += ". None has an open readiness problem."
    else:
        summary += "."
        # Nothing ahead: point at the most recent event that already happened.
        last = latest_past_event(db, actor)
        if last is not None:
            summary += (f" Your most recent past event is {last.title or 'Untitled event'}"
                        f" ({_fmt_when(last.start_time, getattr(last, 'timezone', None))}).")
    return ToolResult("org.overview", blocks, [src], summary=summary, facts={
        "upcoming": [{"title": e["title"], "start": iso(e["start_time"]),
                      "readiness": e.get("readiness_state"), "failing": e.get("failing", [])}
                     for e in upcoming],
        "live_sessions": live})


# ── Event list ───────────────────────────────────────────────────────────────────────

def _scoped_events(db: Session, actor: Actor):
    """The caller's events: admins see every event of the organization; anyone else only events
    they created or are assigned to. Deleted events never appear."""
    from app.models.event import EventAssignment

    q = select(Event).where(Event.org_id == actor.org_id, Event.deleted_at.is_(None))
    admin = is_org_admin(actor.user)
    if not admin:
        assigned = select(EventAssignment.event_id).where(EventAssignment.user_id == actor.user.id)
        q = q.where((Event.created_by == actor.user.id) | (Event.id.in_(assigned)))
    return q, admin


# "show draft events", "list cancelled events": a status word narrows the event list.
STATUS_FILTERS = {
    "draft": ("draft",), "published": ("published",), "scheduled": ("scheduled",),
    "cancelled": ("cancelled",), "archived": ("archived",), "armed": ("armed", "ready_to_arm"),
}


def _past_clause():
    """An event is past once it ended, or its start time has gone by without it being on air.
    Drafts with no start time are not "past": they never happened."""
    return or_(Event.status == "ended",
               and_(Event.start_time.isnot(None), Event.start_time < now(),
                    Event.status.notin_(ON_AIR)))


def latest_past_event(db: Session, actor: Actor):
    q, _ = _scoped_events(db, actor)
    return db.scalars(q.where(_past_clause()).order_by(
        Event.start_time.desc().nullslast(), Event.created_at.desc()).limit(1)).first()


@register(id="org.events", title="Events", owner="Events service", risk="R0",
          capability="event_analysis")
def org_events(db: Session, actor: Actor, ctx: ToolContext) -> ToolResult:
    """The caller's events, newest first. ``ctx.params["when"] == "past"`` narrows to events
    that already happened (with ``limit``); otherwise the ten most recent of any kind."""
    from .. import platform_scope
    if platform_scope.in_scope(actor, ctx.route):
        # Event lists are tenant content: a Super Admin's chat never lists another
        # organization's events (platform_scope), and their own tenant is not "the platform".
        src = Source(id="platform:events", label="Platform scope", source_class="authoritative",
                     owner="Events service", updated_at=now())
        text = ("Event lists belong to each organization, so Guide does not list them from the "
                "Command Center. Use Live Events for what is on air and upcoming across the "
                "platform, or ask about platform analytics, support and health.")
        return ToolResult("org.events", [notice("info", text, rule="Platform scope")], [src],
                          summary=text, actions=[nav("Open Live Events", "/admin/live-events")],
                          facts={"scope": "platform", "listed": False})
    past = ctx.params.get("when") == "past"
    status = ctx.params.get("status") if ctx.params.get("status") in STATUS_FILTERS else None
    limit = max(1, min(int(ctx.params.get("limit") or 10), 25)) if past else 10
    q, admin = _scoped_events(db, actor)
    if past:
        q = q.where(_past_clause())
    elif status:
        q = q.where(Event.status.in_(STATUS_FILTERS[status]))
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    events = db.scalars(q.order_by(Event.start_time.desc().nullslast(),
                                   Event.created_at.desc()).limit(limit)).all()
    src = Source(id="org:events", label="Events", source_class="authoritative",
                 owner="Events service", updated_at=now())
    rows = [row(e.title or "Untitled event", "info",
                value=(e.status or "").replace("_", " ").title(),
                detail=_fmt_when(e.start_time, e.timezone)) for e in events]
    if past:
        empty = "No past events in your organization yet" if admin else "You have no past events"
    elif status:
        empty = f"No {status} events" + (" in your organization" if admin else " for you")
    else:
        empty = ("No events in your organization yet" if admin
                 else "You have not been assigned any events")
    scope = "your organization" if admin else "you"
    if not total:
        summary = empty + "."
    elif past:
        listed = "; ".join(f"{e.title or 'Untitled event'} ({_fmt_when(e.start_time, e.timezone)}, "
                           f"{(e.status or '').replace('_', ' ')})" for e in events)
        head = (f"Your {len(events)} most recent past event(s)" if total > len(events) else
                f"You have {total} past event(s)")
        summary = f"{head}: {listed}."
    else:
        label = f"{status} event(s)" if status else "event(s)"
        listed = "; ".join(f"{e.title or 'Untitled event'} ({(e.status or '').replace('_', ' ')}, "
                           f"{_fmt_when(e.start_time, e.timezone)})" for e in events)
        summary = f"{total} {label} for {scope}: {listed}" + (
            f" — the {len(events)} most recent are listed." if total > len(events) else ".")
    title = "Past events" if past else (f"{status.title()} events" if status else "Events")
    return ToolResult("org.events", [status_card(title, rows or [row(empty, "info")], [src],
                                                 subtitle=f"{total} total")], [src],
                      summary=summary, actions=[nav("Open events", "/organization/events")],
                      facts={"total": total, "when": "past" if past else (status or "all"),
                             "scope": "organization" if admin else "assigned",
                             "events": [{"title": e.title, "status": e.status,
                                         "start": iso(e.start_time)} for e in events]})


# ── Event configuration ──────────────────────────────────────────────────────────────

@register(id="event.summary", title="Event configuration", owner="Events service",
          risk="R0", capability="event_analysis", needs_event=True)
def event_summary(db: Session, actor: Actor, ctx: ToolContext) -> ToolResult:
    ev = ctx.event
    src = _event_source(ev)
    hosts = ops_svc._event_hosts(db, [ev.id])
    on = lambda flag: "active" if flag else "inactive"  # noqa: E731
    rows = [
        row("Status", "info", value=ev.status.replace("_", " ").title()),
        row("Starts", "info", value=_fmt_when(ev.start_time, ev.timezone)),
        row("Impact", "info", value=(ev.impact or "standard").title()),
        row("Host", "ready" if hosts.get(ev.id) else "review",
            value=hosts.get(ev.id) or "No host assigned"),
        row("Audience access", "info", value=(ev.visibility or "public").title()),
        row("Registration", on(ev.registration_required),
            value="Required" + (f" (limit {ev.registration_limit})" if ev.registration_limit
                                else "") if ev.registration_required else "Not required"),
        row("Recording", on(ev.recording_enabled),
            value="Enabled" if ev.recording_enabled else "Disabled"),
        row("Chat", on(ev.chat_enabled), value="On" if ev.chat_enabled else "Off"),
        row("Q&A", on(ev.qa_enabled), value="On" if ev.qa_enabled else "Off"),
        row("Polls", on(ev.polls_enabled), value="On" if ev.polls_enabled else "Off"),
        row("Waiting room", on(ev.waiting_room_enabled),
            value="On" if ev.waiting_room_enabled else "Off"),
    ]
    return ToolResult("event.summary", [status_card(ev.title or "Untitled event", rows, [src])],
                      [src], summary=(
                          f"{ev.title or 'Untitled event'} is {ev.status.replace('_', ' ')}. "
                          f"Scheduled start: {_fmt_when(ev.start_time, ev.timezone)}. "
                          f"Host: {hosts.get(ev.id) or 'no host assigned'}. "
                          f"Chat {'on' if ev.chat_enabled else 'off'}, "
                          f"Q&A {'on' if ev.qa_enabled else 'off'}, "
                          f"polls {'on' if ev.polls_enabled else 'off'}, "
                          f"waiting room {'on' if ev.waiting_room_enabled else 'off'}, "
                          f"recording {'enabled' if ev.recording_enabled else 'disabled'}."),
                      actions=[nav("Open event", event_href(actor, ev))],
                      mode="live" if ev.status in ON_AIR else "standard",
                      facts={"title": ev.title, "status": ev.status,
                             "start": iso(ev.start_time), "visibility": ev.visibility,
                             "host": hosts.get(ev.id), "recording": ev.recording_enabled,
                             "registration_required": ev.registration_required,
                             "chat": ev.chat_enabled, "qa": ev.qa_enabled,
                             "polls": ev.polls_enabled, "waiting_room": ev.waiting_room_enabled})


# ── Readiness ────────────────────────────────────────────────────────────────────────

def compute_readiness(db: Session, ev) -> dict:
    """The readiness service's own verdict for one event (same gates as the Super Admin
    readiness page and the org overview)."""
    hosts = ops_svc._event_hosts(db, [ev.id])
    single_path = set(db.scalars(select(GovernanceRecord.event_id).where(
        GovernanceRecord.kind == "single_path_override",
        GovernanceRecord.resolved_at.is_(None), GovernanceRecord.event_id == ev.id)).all())
    gates = ops_svc._gate_results(ev, hosts, single_path)
    commercial = ops_svc._commercial_gate(db, ev)
    if commercial is not None:
        gates = gates + [commercial]
    return {"verdict": ops_svc._verdict(gates), "gates": gates}


@register(id="event.readiness", title="Event readiness", owner="Readiness service",
          risk="R0", capability="event_analysis", needs_event=True)
def event_readiness(db: Session, actor: Actor, ctx: ToolContext) -> ToolResult:
    ev = ctx.event
    result = compute_readiness(db, ev)
    verdict = result["verdict"]
    state, label = VERDICT_STATE[verdict]
    ready_src = Source(id=f"readiness:{ev.id}", label="Readiness gates",
                       source_class="authoritative", owner="Readiness service", updated_at=now())
    rows = [row(g["label"].split(":")[0], "ready" if g["passed"] else
                ("blocked" if g["required"] else "review"),
                detail=None if g["passed"] else (
                    (g["label"].split(": ", 1)[1] if ": " in g["label"] else "Not met")
                    + (" · required for this event" if g["required"] else " · recommended")))
            for g in result["gates"]]

    planning = _planning_rows(db, ev)
    sources = [ready_src, _event_source(ev)]
    blocks = [readiness_card(f"Readiness · {ev.title}", state, label, rows, sources,
                             note="Guide explains readiness; it cannot change it. Only the "
                                  "readiness service moves an event to Ready.")]
    if planning["rows"]:
        plan_src = Source(id=f"planning:{ev.id}", label="Event planning requirements",
                          source_class="authoritative", owner="Event planning service",
                          updated_at=planning["updated_at"])
        sources.append(plan_src)
        blocks.append(status_card("Planning", planning["rows"], [plan_src]))
    failing = [g["label"] for g in result["gates"] if not g["passed"]]
    total = len(result["gates"])
    tally = f"{total - len(failing)} of {total} readiness checks passed. "
    if ev.status in ON_AIR:
        direct = "This event is already on air; readiness gates applied before going live."
    elif verdict == "passed":
        direct = "Yes — every readiness gate for this event currently passes."
    else:
        direct = ("Not yet. " + (f"{len(failing)} gate(s) are not met: "
                                 + "; ".join(failing) + "." if failing else ""))
    actions = [nav("Review event setup", event_href(actor, ev))]
    return ToolResult("event.readiness", blocks, sources, summary=direct.rstrip() + " " + tally.rstrip(), actions=actions,
                      mode="live" if ev.status in ON_AIR else "standard",
                      facts={"event": ev.title, "verdict": verdict, "failing_gates": failing,
                             "planning_outstanding": planning["outstanding"]})


def _planning_rows(db: Session, ev) -> dict:
    reqs = db.scalars(select(EventPlanningRequirement).where(
        EventPlanningRequirement.event_id == ev.id,
        EventPlanningRequirement.org_id == ev.org_id)).all()
    state = {"complete": "ready", "not_applicable": "ready", "in_progress": "review",
             "incomplete": "review", "blocked": "blocked"}
    rows, outstanding, updated = [], [], None
    for r in sorted(reqs, key=lambda r: r.category):
        rows.append(row(r.category.replace("_", " ").title(), state.get(r.status, "unknown"),
                        detail=None if r.status in ("complete", "not_applicable") else
                        ("Blocking · " if r.blocking else "") + r.status.replace("_", " ")))
        if r.status not in ("complete", "not_applicable"):
            outstanding.append(r.category)
        updated = max(filter(None, [updated, r.completed_at, r.created_at]), default=updated)
    return {"rows": rows, "outstanding": outstanding, "updated_at": updated}


# ── Audience access ──────────────────────────────────────────────────────────────────

@register(id="event.access", title="Audience access", owner="Access policy service",
          risk="R0", capability="event_analysis", needs_event=True)
def event_access(db: Session, actor: Actor, ctx: ToolContext) -> ToolResult:
    ev = ctx.event
    t = now()
    regs = db.scalar(select(func.count(EventRegistration.id)).where(
        EventRegistration.event_id == ev.id)) or 0
    links = db.scalars(select(EventAccessLink).where(
        EventAccessLink.event_id == ev.id, EventAccessLink.org_id == actor.org_id)).all()
    active = [lk for lk in links if lk.revoked_at is None
              and (lk.expires_at is None or lk.expires_at > t)]
    expiring = [lk for lk in active if lk.expires_at and lk.expires_at - t < timedelta(hours=24)]
    denials = db.execute(select(JoinDenial.reason, func.count()).where(
        JoinDenial.event_id == ev.id, JoinDenial.org_id == actor.org_id,
        JoinDenial.created_at >= t - timedelta(days=7)).group_by(JoinDenial.reason)).all()

    src = _event_source(ev)
    link_src = Source(id=f"access:{ev.id}", label="Access links and registrations",
                      source_class="authoritative", owner="Access policy service", updated_at=t)
    at_capacity = bool(ev.registration_limit and regs >= ev.registration_limit)
    rows = [
        row("Access profile", "info", value=(ev.visibility or "public").title(),
            detail=VISIBILITY_TEXT.get(ev.visibility)),
        row("Registration", "active" if ev.registration_required else "inactive",
            value="Required" if ev.registration_required else "Not required"),
        row("Registrations", "review" if at_capacity else "info",
            value=f"{regs}" + (f" of {ev.registration_limit}" if ev.registration_limit else ""),
            detail="At capacity — new registrations are refused" if at_capacity else None),
        row("Active access links", "active" if active else "inactive", value=str(len(active)),
            detail=(f"{len(expiring)} expire within 24 hours" if expiring else None)),
        row("Revoked or expired links", "info", value=str(len(links) - len(active))),
    ]
    blocks = [status_card(f"Audience access · {ev.title}", rows, [src, link_src])]
    if denials:
        blocks.append(status_card("Refused joins (last 7 days)", [
            row(reason.replace("_", " ").capitalize(), "review", value=str(n))
            for reason, n in sorted(denials, key=lambda d: -d[1])], [link_src]))
    if expiring:
        blocks.append(notice("warning", f"{len(expiring)} access link(s) expire within 24 hours.",
                             rule="Access policy service"))
    blocks.append(notice("info", "Access link secrets are never shown in Guide. Manage links "
                                 "in the event's access settings."))
    return ToolResult("event.access", blocks, [src, link_src],
                      summary=f"{ev.title} is {ev.visibility or 'public'}"
                              + (" with registration required." if ev.registration_required
                                 else " without registration.")
                              + f" {regs} registered"
                              + (f" of {ev.registration_limit}." if ev.registration_limit else "."),
                      actions=[nav("Review access", event_href(actor, ev))],
                      facts={"visibility": ev.visibility, "registrations": regs,
                             "registration_limit": ev.registration_limit,
                             "active_links": len(active), "expiring_links": len(expiring),
                             "denials_7d": {r: n for r, n in denials}})


# ── Planning / run-of-show context ───────────────────────────────────────────────────

@register(id="event.planning", title="Planning and rehearsals", owner="Event planning service",
          risk="R0", capability="event_analysis", needs_event=True)
def event_planning(db: Session, actor: Actor, ctx: ToolContext) -> ToolResult:
    ev = ctx.event
    intake = db.scalar(select(EventIntake).where(EventIntake.event_id == ev.id,
                                                 EventIntake.org_id == ev.org_id))
    planning = _planning_rows(db, ev)
    rehearsals = db.scalars(select(EventRehearsal).where(
        EventRehearsal.event_id == ev.id, EventRehearsal.org_id == ev.org_id)
        .order_by(EventRehearsal.scheduled_at)).all()
    src = Source(id=f"planning:{ev.id}", label="Event planning",
                 source_class="authoritative", owner="Event planning service",
                 updated_at=planning["updated_at"] or (intake.opened_at if intake else None))
    blocks = []
    if intake:
        blocks.append(status_card("Event intake", [
            row("Intake", "ready" if intake.status == "completed" else "review",
                value=intake.status.replace("_", " ").title(),
                detail=("Outstanding: " + ", ".join(intake.outstanding_sections or []))
                if intake.outstanding_sections else None)], [src]))
    if planning["rows"]:
        blocks.append(status_card("Requirements", planning["rows"], [src]))
    if rehearsals:
        rstate = {"completed": "ready", "scheduled": "info", "needs_repeat": "review",
                  "canceled": "inactive"}
        blocks.append(status_card("Rehearsals", [
            row(_fmt_when(r.scheduled_at, r.timezone_name), rstate.get(r.status, "unknown"),
                value=r.status.replace("_", " ").title(),
                detail=("Repeat required" if r.repeat_required else None))
            for r in rehearsals], [src]))
    blocks.append(notice("info", "ZoikoStream has no cue-by-cue run-of-show yet. Guide shows the "
                                 "intake, planning requirements and rehearsals that exist."))
    outstanding = planning["outstanding"] + (intake.outstanding_sections or [] if intake else [])
    summary = ("Planning is complete." if not outstanding and (intake or planning["rows"])
               else f"{len(outstanding)} planning item(s) are outstanding."
               if outstanding else "No planning has been started for this event.")
    return ToolResult("event.planning", blocks, [src], summary=summary,
                      actions=[nav("Open event planning", event_href(actor, ev))],
                      facts={"intake": intake.status if intake else None,
                             "outstanding": outstanding,
                             "rehearsals": [{"at": iso(r.scheduled_at), "status": r.status}
                                            for r in rehearsals]})

