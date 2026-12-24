"""Host / producer domain: broadcast lifecycle, recording, live control settings, stage
management and analytics.

This module EXTENDS services/moderation.py rather than standing beside it: its actions are
registered into the same dispatcher (one socket, one auth check, one audit path) and its
snapshot contribution is registered as a snapshot extra. Nothing here duplicates the
moderation module's chat/Q&A/poll/announcement logic — the host console reuses it.

Import direction is one-way (broadcast -> moderation) to keep it acyclic; routers/live.py
imports this module, which is what performs the registration.

Two rules this file sticks to:

  * A control that cannot be enforced says so. Every LiveKit call returns whether it
    actually took effect, and that boolean is stored and broadcast. The console shows
    "recorded, not enforced" instead of implying a stream was cut or a file was written.
  * No invented telemetry. Every analytics number below is computed from a real row, a
    real presence record or a real timestamp. Things with no source in this stack
    (per-viewer geography, encoder bitrate) are reported as null with a reason, never
    filled with a plausible number.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError

from ..crud import commercial as commercial_crud
from ..crud.admin import get_feature_flag_by_key
from ..crud.event import status_transition_error
from ..models import (
    SUBSCRIPTION_ENTITLED_STATES,
    AnalyticsSnapshot,
    BroadcastSession,
    Event,
    LiveIngressEndpoint,
    LiveMessage,
    LivePoll,
    LiveQuestion,
    LiveRecording,
    Organization,
    Subscription,
    User,
)
from . import bus, livekit, platform_settings, validation, webhooks
from . import moderation as mod

log = logging.getLogger(__name__)

SAMPLE_SECONDS = 15          # analytics sampling cadence == retention-graph resolution
RETENTION_POINTS = 240       # ~1h of history at 15s in the initial snapshot

# Live control defaults. Seeded from the Event's stored feature flags on first go-live, then
# owned by the session so a mid-broadcast toggle never rewrites the event's configuration.
DEFAULT_SETTINGS = {
    "chat_enabled": True, "qa_enabled": True, "polls_enabled": True, "reactions_enabled": True,
    "slow_mode_seconds": 0, "subscriber_only": False, "emoji_only": False,
    "profanity_filter": True, "spam_filter": True, "auto_moderation": False,
    "waiting_room": False, "raise_hand_enabled": True, "allow_screen_share": True,
    # Media TARGETS — what the host asked the encoder for. What the browser actually
    # granted is reported back separately by the publisher (see participant.state).
    "resolution": "1080p", "framerate": 30, "bitrate_kbps": 4500, "adaptive": True,
    "noise_cancellation": True, "echo_cancellation": True, "auto_gain": True,
    "mic_gain": 100, "speaker_volume": 100, "background": "none",
    "recording_quality": "1080p", "auto_upload": True,
}

RESOLUTIONS = ("720p", "1080p", "2k", "4k")
BACKGROUNDS = ("none", "blur", "image")

# Whitelist + validation for the single settings action. A dict of specs beats twenty
# near-identical handlers, and an unknown key is dropped rather than trusted.
_BOOL = "bool"
SETTING_SPECS: dict[str, object] = {
    **{k: _BOOL for k in (
        "chat_enabled", "qa_enabled", "polls_enabled", "reactions_enabled", "subscriber_only",
        "emoji_only", "profanity_filter", "spam_filter", "auto_moderation", "waiting_room",
        "raise_hand_enabled", "allow_screen_share", "adaptive", "noise_cancellation",
        "echo_cancellation", "auto_gain", "auto_upload",
    )},
    "slow_mode_seconds": (0, 300),
    "framerate": (15, 60),
    "bitrate_kbps": (500, 20000),
    "mic_gain": (0, 200),
    "speaker_volume": (0, 100),
    "resolution": RESOLUTIONS,
    "recording_quality": RESOLUTIONS,
    "background": BACKGROUNDS,
}


def clean_settings(patch: dict, max_bitrate_kbps: int | None = None) -> dict:
    """Keep only known keys with valid values. Returns the accepted subset.

    `max_bitrate_kbps` narrows bitrate_kbps's own range (SETTING_SPECS' static 500-20000)
    down to the platform's configured ceiling (Settings.jsx's "Storage & Streaming Limits"
    panel, services.platform_settings.max_bitrate_kbps) — a host can still request less,
    never more, than what the platform allows."""
    specs = SETTING_SPECS
    if max_bitrate_kbps is not None:
        lo, hi = SETTING_SPECS["bitrate_kbps"]
        specs = {**SETTING_SPECS, "bitrate_kbps": (lo, min(hi, max_bitrate_kbps))}
    out = {}
    for key, spec in specs.items():
        if key not in patch:
            continue
        value = patch[key]
        if spec == _BOOL:
            out[key] = bool(value)
        elif isinstance(spec, tuple) and len(spec) == 2 and all(isinstance(x, int) for x in spec):
            try:
                out[key] = max(spec[0], min(int(value), spec[1]))
            except (TypeError, ValueError):
                continue
        elif isinstance(spec, tuple) and value in spec:
            out[key] = value
    return out


# ── session state ─────────────────────────────────────────────────────────────

def _iso(dt):
    return mod._iso(dt)


def session_out(s: BroadcastSession | None, settings: dict | None = None) -> dict:
    if s is None:
        return {"id": None, "status": "preview", "started_at": None, "paused_at": None,
                "ended_at": None, "paused_ms": 0, "peak_viewers": 0,
                "settings": {**DEFAULT_SETTINGS, **(settings or {})}}
    return {
        "id": str(s.id), "status": s.status, "started_at": _iso(s.started_at),
        "paused_at": _iso(s.paused_at), "ended_at": _iso(s.ended_at),
        "paused_ms": s.paused_ms, "peak_viewers": s.peak_viewers,
        "ended_reason": s.ended_reason,
        # The live copy wins: the bus is authoritative while a broadcast is running.
        "settings": {**DEFAULT_SETTINGS, **(s.settings or {}), **(settings or {})},
    }


# ── MED-007 recording health (ZST-EC-001) ───────────────────────────────────────────────
# Thin module-level wrappers so the tx workers below stay readable and the import stays lazy
# (recording_comms reaches broadcast indirectly through media_comms -> org_comms). Every one
# of these is called INSIDE the worker that commits the state it describes, so a notice can
# only ever describe a capture that authoritatively exists.

def recording_comms_notify_started(db, recording) -> None:
    """ZST-EC-001 MED-007. Internal operator + asset-owner notice."""
    try:
        from . import recording_comms

        recording_comms.notify_started(db, recording_comms.media_comms._Bg(), recording)
    except Exception:  # noqa: BLE001 - a notice must never break starting a recording
        log.exception("MED-007 start notice failed")


def recording_comms_notify_stopped(db, recording) -> None:
    try:
        from . import recording_comms

        recording_comms.notify_stopped(db, recording_comms.media_comms._Bg(), recording)
    except Exception:  # noqa: BLE001
        log.exception("MED-007 stop notice failed")


def recording_comms_record_health(db, recording) -> None:
    """Re-evaluate capture health after a path's outcome changed."""
    try:
        from . import recording_comms

        recording_comms.record_health(db, recording_comms.media_comms._Bg(), recording)
    except Exception:  # noqa: BLE001
        log.exception("MED-007 health evaluation failed")


def recording_out(r: LiveRecording) -> dict:
    return {
        "id": str(r.id), "status": r.status, "quality": r.quality,
        "started_at": _iso(r.started_at), "paused_at": _iso(r.paused_at),
        "stopped_at": _iso(r.stopped_at), "paused_ms": r.paused_ms,
        "size_bytes": r.size_bytes, "file_url": r.file_url,
        "auto_upload": r.auto_upload, "enforced": r.enforced, "error": r.error,
        # "primary" | "secondary" under dual recording (see _recording_start); unset for an
        # ordinary single-path event, same as every row before dual recording existed.
        "role": r.role,
    }


# LiveKit EgressStatus values that mean the job is over. Names, not numbers: the enum's
# integer values are a protocol detail, and comparing by name survives a protobuf bump.
_EGRESS_TERMINAL = {"EGRESS_COMPLETE", "EGRESS_FAILED", "EGRESS_ABORTED", "EGRESS_LIMIT_REACHED"}
_EGRESS_ACTIVE = {"EGRESS_STARTING", "EGRESS_ACTIVE", "EGRESS_ENDING"}


def egress_status_name(egress_info) -> str:
    """The status as a NAME, however the SDK hands it over (enum, int, or already a str)."""
    raw = getattr(egress_info, "status", None)
    return getattr(raw, "name", None) or (raw if isinstance(raw, str) else str(raw))


async def reconcile_stuck_recording(recording_id, egress_id: str) -> str:
    """Ask LiveKit what became of one egress job whose webhook never arrived.

    Returns what was decided, for logging:
        "finalized"  - LiveKit says it ended; the row was written through the SAME path the
                       webhook uses (record_egress_result), so there is one finaliser.
        "active"     - still running. Left alone.
        "unknown"    - LiveKit could not tell us. Left alone, deliberately: a recording that
                       might still be running must never be marked failed on a guess, and a
                       missing answer is not evidence of failure.
    """
    info = await livekit.get_egress(egress_id)
    if info is None:
        return "unknown"
    status = egress_status_name(info)
    if status in _EGRESS_ACTIVE:
        return "active"
    if status not in _EGRESS_TERMINAL:
        return "unknown"
    # Terminal: reuse the webhook's own writer so a reconciled row is indistinguishable
    # from one finalised normally — same size accounting, same status mapping.
    await asyncio.to_thread(record_egress_result, info)
    log.warning("recording %s reconciled from LiveKit (%s) — the egress_ended webhook never "
                "arrived; check webhook delivery to /api/live/webhooks/livekit",
                recording_id, status)
    return "finalized"


def record_egress_result(egress_info) -> dict | None:
    """Called from the egress_ended webhook — no Ctx here, this is LiveKit talking to us
    server-to-server, not a signed-in operator. Finds the LiveRecording row by egress_id
    and writes back what actually happened: real size, final status, any error LiveKit
    reported. file_url is NOT touched — it already holds the object key we told LiveKit to
    write to (see _recording_start), which is what services.livekit.signed_url() needs;
    LiveKit's reported `location` is a gs:// URI, not something a browser can fetch."""
    db = mod.SessionLocal()
    try:
        r = db.scalar(select(LiveRecording).where(LiveRecording.egress_id == egress_info.egress_id))
        if r is None:
            return None
        info = egress_info.file_results[0] if egress_info.file_results else egress_info.file
        r.status = "failed" if egress_info.error else "stopped"
        r.stopped_at = r.stopped_at or datetime.now(timezone.utc)
        if info is not None and info.size is not None and info.size >= 0:
            # Delta, not absolute — this webhook can retry with the same final size, and
            # storage_used_gb is a running total across every recording the org has made.
            delta_bytes = info.size - (r.size_bytes or 0)
            r.size_bytes = info.size
            if delta_bytes:
                org = db.get(Organization, r.org_id)
                if org is not None:
                    org.storage_used_gb = round(float(org.storage_used_gb or 0) + delta_bytes / (1024 ** 3), 3)
        if egress_info.error:
            r.error = egress_info.error
        db.commit()
        db.refresh(r)
        # A single-path event's replay entitlement can advance straight to
        # READY_FOR_REVIEW here; a dual-path event's other side may still be recording,
        # so this is a no-op until services/validation.py's ticker sees both — see that
        # function's own docstring. Never publishes anything itself (BRD "never
        # auto-publish on event end").
        validation.on_recording_captured(db, r)
        # LiveKit has just told us what this path actually did. That is the only moment a
        # mid-capture path failure becomes knowable, so health is re-evaluated here and the
        # stop notice is attempted again (claim-guarded, so it sends at most once).
        recording_comms_record_health(db, r)
        recording_comms_notify_stopped(db, r)
        out = recording_out(r)
        webhooks.enqueue(db, r.org_id, "recording.failed" if egress_info.error else "recording.ready", {
            "event_id": str(r.event_id), "recording_id": out["id"], "role": out["role"],
        })
        return out
    finally:
        db.close()


def ingress_out(i: LiveIngressEndpoint) -> dict:
    return {
        "id": str(i.id), "event_id": str(i.event_id), "title": i.title,
        "input_type": i.input_type, "state": i.state, "enforced": i.enforced, "error": i.error,
    }


def record_ingress_status(ingress_info) -> tuple[str, dict] | None:
    """Called from the ingress_started/ingress_ended LiveKit webhook — no Ctx here, same
    reasoning as record_egress_result: this is LiveKit talking to us server-to-server, not
    a signed-in operator. Looked up by ingress_id, not room: IngressInfo doesn't reliably
    carry room_name before a room exists for an ingress-only lifecycle event (no publisher
    has connected yet), so resolving via our own row is the only reliable path.
    Returns (event_id, ingress_out dict) for the caller to broadcast, or None if the row is
    already gone (e.g. an admin deleted it before this webhook arrived)."""
    db = mod.SessionLocal()
    try:
        row = db.scalar(
            select(LiveIngressEndpoint).where(LiveIngressEndpoint.ingress_id == ingress_info.ingress_id)
        )
        if row is None:
            return None
        state = ingress_info.state
        row.state = livekit.ingress_state_name(state.status) if state else "inactive"
        if state and state.error:
            row.error = state.error
        db.commit()
        db.refresh(row)
        # ZST-EC-001 MED-002. Fold the raw status into the loss clock. This ANNOUNCES
        # nothing: whether a loss has persisted long enough to be an interruption
        # cannot be judged the instant it drops, so the threshold is evaluated on the
        # ticker (media_comms.sweep).
        try:
            from . import media_comms

            media_comms.observe_signal(db, row)
        except Exception:  # noqa: BLE001 - accounting must not break the webhook
            log.exception("MED-002 signal observation failed for ingress %s", row.id)
        return str(row.event_id), ingress_out(row)
    finally:
        db.close()


def _current_session(db, ctx) -> BroadcastSession | None:
    """The session this console is controlling: the newest one that hasn't ended."""
    return db.scalar(
        select(BroadcastSession)
        .where(BroadcastSession.event_id == ctx.event_id,
               BroadcastSession.org_id == ctx.org_id,
               BroadcastSession.ended_at.is_(None))
        .order_by(BroadcastSession.created_at.desc())
    )


def _stream_quota_denial(db, org_id) -> str | None:
    """Return a customer-safe reason when a new broadcast lacks or exhausts quota."""
    org = db.get(Organization, org_id)
    if org is None:
        return "Streaming quotas are unavailable for this organization"

    from . import org as org_svc
    hours = org_svc.effective_streaming_hours_quota(db, org_id)
    concurrency = org_svc.effective_concurrent_streams_quota(db, org_id)
    if not hours["configured"] or not concurrency["configured"]:
        return "Streaming quotas are not configured for this organization — contact your administrator"
    if hours["limit"] is not None:
        used_hours = org_svc._streaming_seconds(db, org_id) / 3600
        if used_hours >= hours["limit"]:
            return "Streaming-hours quota reached — end or review an existing broadcast before starting another"
    if concurrency["limit"] is not None:
        active = org_svc.active_stream_count(db, org_id)
        if active >= concurrency["limit"]:
            return "Concurrent-stream limit reached — end an existing broadcast before starting another"
    return None


_RECORDING_ROLE_ORDER = case(
    (LiveRecording.role == "primary", 0), (LiveRecording.role == "secondary", 1), else_=0
)


def _current_recordings(db, ctx) -> list[LiveRecording]:
    """Every row still active for the CURRENT broadcast session (one, or two under dual
    recording — see _recording_start), primary first. Pause/resume/stop act on the whole
    set; callers that only want "the" recording for a summary field use actives[0].

    Scoped by session_id, not just event_id: a recording orphaned by a crash in an earlier
    session (row never reached "stopped"/"failed") must never be reported "active" once a
    later, unrelated Go Live opens a new session for the same event — that was the audit's
    "stale recording from an old broadcast session" finding. A recording started before any
    session existed (during preview) has session_id NULL, so it's matched by the no-session
    branch below rather than silently excluded."""
    session = _current_session(db, ctx)
    q = select(LiveRecording).where(
        LiveRecording.event_id == ctx.event_id,
        LiveRecording.org_id == ctx.org_id,
        LiveRecording.status.in_(("recording", "paused")),
    )
    q = q.where(LiveRecording.session_id == session.id) if session else q.where(LiveRecording.session_id.is_(None))
    return db.scalars(q.order_by(_RECORDING_ROLE_ORDER, LiveRecording.created_at)).all()


def _feature_enabled(db, key: str, default: bool) -> bool:
    """A Super Admin console-managed kill switch (FeatureFlag rows, admin-created — see
    models/feature_flag.py, whose own docstring flags that nothing reads them yet). No row
    for `key` means nobody has created it, which must mean "unchanged from default", not
    "off" — an absent flag can never itself turn a feature off."""
    flag = get_feature_flag_by_key(db, key)
    return flag.enabled if flag else default


def _storage_over_limit(db, org_id) -> bool:
    """Whether a recording may be admitted under its effective server-side storage quota."""
    org = db.get(Organization, org_id)
    if org is None:
        return True
    from . import org as org_svc
    quota = org_svc.effective_storage_quota(db, org_id)
    if not quota["configured"]:
        return True
    limit = quota["limit"]
    return limit is not None and float(org.storage_used_gb or 0) >= limit


def _seed_settings(ev: Event | None) -> dict:
    """First go-live inherits the event's configured feature flags, so the console opens
    matching what the organiser set up rather than a generic default.
    A missing row (deleted mid-session) falls back to defaults rather than raising — this
    runs on every socket accept, and one stale id must not refuse every connection.

    Category no longer changes what is seeded. Funeral / Memorial used to force
    chat/qa/polls/raise_hand/reactions off here regardless of the stored Event columns; that
    restriction is retired by product decision, so going live now carries the organiser's
    saved configuration through unchanged, exactly as it does for every other category."""
    if ev is None:
        return dict(DEFAULT_SETTINGS)
    seeded = {
        **DEFAULT_SETTINGS,
        "chat_enabled": ev.chat_enabled,
        "qa_enabled": ev.qa_enabled,
        "polls_enabled": ev.polls_enabled,
        "waiting_room": ev.waiting_room_enabled,
        "raise_hand_enabled": ev.raise_hand_enabled,
        "allow_screen_share": ev.allow_screen_share,
        # auto_upload (whether a captured file auto-uploads once recording stops) takes the
        # plain default — recording itself is always a deliberate host action (ACTIONS/
        # _recording_start), never automatic on go-live. The Event.auto_start_recording
        # column that used to be conflated with this setting has been removed entirely
        # (it was dead: no code path read it to actually start anything, and no frontend
        # form ever exposed it).
    }
    return seeded


async def ensure_state(ctx) -> dict:
    """Make sure the bus holds this event's live settings. Called on every socket accept:
    a worker that just booted (or a Redis that was flushed) rehydrates from the DB instead
    of silently serving defaults and, say, re-enabling a chat the host had turned off."""
    state = await bus.state_get(ctx.event_id)
    if state.get("settings"):
        return state

    def load(db):
        session = _current_session(db, ctx)
        ev = db.get(Event, ctx.event_id)
        settings = (session.settings if session and session.settings else None) or _seed_settings(ev)
        return settings, (session.status if session else "preview")

    settings, status = await mod.tx(load)
    # Flattened alongside `settings` because the chat hot path reads single keys directly.
    return await bus.state_set(ctx.event_id, {**settings, "settings": settings, "status": status})


async def _apply_settings(ctx, patch: dict) -> dict:
    """Persist a settings change to the session row and the bus in one step."""
    def work(db):
        session = _current_session(db, ctx)
        if session is None:
            return None
        session.settings = {**(session.settings or {}), **patch}
        return session.settings

    stored = await mod.tx(work)
    merged = {**DEFAULT_SETTINGS, **(stored or {}), **patch}
    await bus.state_set(ctx.event_id, {**patch, "settings": merged})
    return merged


# ── broadcast lifecycle ───────────────────────────────────────────────────────

def _golive_gate(db, ctx) -> tuple[str, str] | None:
    """Commercial readiness check for the socket go-live path — the same authority the HTTP
    lifecycle route uses. Returns a blocking message and code, or None to proceed.

    An event already live/degraded is a reconnect or a duplicate click, not a new escalation,
    so it is not re-gated (that would refuse a legitimate recovery mid-broadcast).
    """
    ev = db.get(Event, ctx.event_id)
    if ev is None:
        return "Event not found", "event_not_found"
    if ev.status in ("live", "degraded"):
        return None

    # The event's own LIFECYCLE, checked against the same authority the HTTP PATCH route
    # uses (crud.event.status_transition_error) rather than a second opinion — the readiness
    # call below is a commercial question and answers a different one.
    #
    # THE BUG THIS CLOSES: work() below only writes `ev.status = "live"` when the current
    # status is in its own whitelist (published/scheduled/armed/degraded). For any other
    # state — draft, rehearsal, ready_to_arm — it silently SKIPPED that write while still
    # creating the BroadcastSession, setting bus state to "live", and returning
    # broadcast.update. So the host console showed Live, the producer genuinely published
    # media into the LiveKit room, and Event.status never moved — which left
    # routers/events.py's watch_event computing `can_stream` False and handing every viewer
    # a null livekit_token. The result is exactly "the host is live and nobody can watch",
    # invisible on both sides: no error, no log, no failed request.
    #
    # Refusing here converts that silent desync into the visible refusal the console already
    # knows how to render (the host/broadcast.error envelope, useLiveEvent.js's goLiveError).
    # It also makes work()'s whitelist total rather than partial: past this point the status
    # is necessarily one it handles.
    # actor="platform": Go Live is the one path that may enter "live", because it really opens
    # the broadcast; the transition table still decides FROM where (published/scheduled/armed).
    transition = status_transition_error(ev.status, "live", ev.title, actor="platform")
    if transition:
        return transition, "commercial_readiness_blocked"

    evaluation = commercial_crud.golive_readiness(db, ev)
    commercial_crud.audit_golive_decision(
        db, ev, evaluation, actor=db.get(User, ctx.user_id), target_state="live",
    )
    if evaluation["ready"]:
        quota_error = _stream_quota_denial(db, ctx.org_id)
        return (quota_error, "quota_blocked") if quota_error else None
    return (
        "Cannot go live — " + "; ".join(evaluation["blocking_reasons"]),
        "commercial_readiness_blocked",
    )


async def _golive(ctx, payload):
    """Start (or restart) the broadcast. Idempotent: clicking Go Live twice does not create
    a second session or reset the elapsed clock.

    Commercial readiness is enforced BEFORE anything is created (ZST-LE-COM-001 I3, CF-3).
    This handler used to write `ev.status = "live"` straight from published/scheduled with no
    readiness call, which meant an R2 event with an unpaid required milestone and no reserved
    capacity could go live from the host console — bypassing the gate the PATCH lifecycle
    route enforced. Both paths now consult the same authority,
    crud.commercial.golive_block_reason.
    """
    now = datetime.now(timezone.utc)

    # Gate first: no LiveKit room, no BroadcastSession, no side effects at all until the
    # event is commercially allowed to deliver.
    gate = await mod.tx(lambda db: _golive_gate(db, ctx))
    if gate is not None:
        message, code = gate
        return [("host", "broadcast.error", {"error": message, "code": code})]

    # Create the room first so a publisher has somewhere to join.
    enforced = await livekit.ensure_room(ctx.room)

    def work(db):
        ev = db.get(Event, ctx.event_id)
        session = _current_session(db, ctx)
        if session and session.status == "live":
            return session_out(session), None, None
        if session is None or session.status != "paused":
            # Serialize quota evaluation with session creation. Concurrent go-live requests
            # for different events in the same organization must not both consume the last slot.
            locked_org = db.scalar(
                select(Organization).where(Organization.id == ctx.org_id).with_for_update()
            )
            if locked_org is None:
                return None, None, "Streaming quotas are unavailable for this organization"
            denial = _stream_quota_denial(db, ctx.org_id)
            if denial:
                return None, None, denial
        if session is None:
            session = BroadcastSession(event_id=ctx.event_id, org_id=ctx.org_id,
                                       settings=_seed_settings(ev), created_by=ctx.user_id)
            db.add(session)
        if session.status == "paused" and session.paused_at:
            session.paused_ms += int((now - session.paused_at).total_seconds() * 1000)
        session.status = "live"
        media_notify_started(db, session)
        session.started_at = session.started_at or now
        session.paused_at = None
        # The event's own lifecycle only moves forward from a publishable (or armed) state —
        # reuse the existing guard rather than writing "live" unconditionally. Readiness was
        # already cleared by _golive_gate above.
        if ev is not None and ev.status in ("published", "scheduled", "armed", "degraded"):
            ev.status = "live"
            ev.start_time = ev.start_time or now
        elif ev is not None and ev.status != "live":
            # Unreachable via the socket path: _golive_gate above now refuses every status
            # this branch does not handle. Kept — and loud — because reaching it means the
            # gate and this whitelist have drifted apart, and the consequence is the silent
            # failure described in _golive_gate: a live-looking console whose viewers all get
            # a null token. A warning here is what makes that diagnosable instead of a
            # support ticket that says "the stream just doesn't work".
            log.warning(
                "event %s: go-live left Event.status=%r unchanged — viewers will NOT be "
                "issued a stream token (watch_event requires live/degraded). _golive_gate "
                "and _golive's status whitelist have diverged.",
                ctx.event_id, ev.status,
            )
        act = mod.record(db, ctx, "system", "Host started the stream", audit="live.broadcast.golive",
                         target_type="broadcast_session", target_id=session.id,
                         meta={"enforced_in_livekit": enforced})
        return session_out(session), act, None

    try:
        out = await mod.tx(work)
    except IntegrityError:
        # Two concurrent Go Live requests both saw "no open session" and both tried to
        # INSERT one; the partial unique index on (event_id) WHERE ended_at IS NULL (see
        # migrate_broadcast_session_unique.py) rejected the loser instead of allowing a
        # second open BroadcastSession row. Re-running the same work() now sees the
        # winner's already-committed row and takes the idempotent "already live" branch, so
        # the loser's request resolves cleanly instead of surfacing a 500.
        log.info("event %s: concurrent go-live insert conflict, retrying against the winner", ctx.event_id)
        out = await mod.tx(work)
    session, act, quota_error = out
    if quota_error:
        return [("host", "broadcast.error", {"error": quota_error, "code": "quota_blocked"})]
    if act is None:
        # The session was already "live" — an idempotent double-click, OR the host's own
        # reconnect after a producer drop the sampler had marked degraded (see
        # mark_degraded/mark_recovered). Either way, clear a stale degraded flag now rather
        # than waiting up to SAMPLE_SECONDS for the sampler to notice the publisher is back.
        await mark_recovered(str(ctx.event_id), str(ctx.org_id))
    # A new go-live has NOT been confirmed publishing yet, so the previous session's (or
    # this session's pre-drop) report must not carry over — that stale True is exactly what
    # would let a failed publish inherit a healthy LIVE. False, not None: the producer is
    # expected to report, and until it does the honest answer is "not confirmed". The
    # DEGRADE_GRACE_SECONDS window is what keeps this from degrading a normal warm-up.
    await bus.state_set(ctx.event_id, {
        "status": "live", "started_at": session["started_at"],
        MEDIA_PUBLISHING_KEY: False,
        # Spent. Left behind, a refreshed console picked it up again, and one still running
        # after an early Go Live would have resumed a broadcast the host had since paused.
        "countdown_until": None,
    })
    if act:  # only the transition that actually happened, not a redundant "already live" call
        await mod.tx(lambda db: webhooks.enqueue(db, ctx.org_id, "session.started", {
            "event_id": str(ctx.event_id), "session_id": session["id"],
        }))
    frames = [("broadcast", "broadcast.update", {**session, "enforced": enforced})]
    if act:
        frames.append(("activity", "activity.new", act))
    return frames


async def _pause(ctx, payload):
    now = datetime.now(timezone.utc)

    def work(db):
        session = _current_session(db, ctx)
        if session is None or session.status != "live":
            return None
        session.status, session.paused_at = "paused", now
        return session_out(session), mod.record(
            db, ctx, "system", "Host paused the stream", audit="live.broadcast.pause",
            target_type="broadcast_session", target_id=session.id)

    out = await mod.tx(work)
    if not out:
        return "The broadcast isn't live"
    await bus.state_set(ctx.event_id, {"status": "paused"})
    await mod.tx(lambda db: webhooks.enqueue(db, ctx.org_id, "session.paused", {
        "event_id": str(ctx.event_id), "session_id": out[0]["id"],
    }))
    return [("broadcast", "broadcast.update", out[0]), ("activity", "activity.new", out[1])]


async def _resume(ctx, payload):
    now = datetime.now(timezone.utc)

    def work(db):
        session = _current_session(db, ctx)
        if session is None or session.status != "paused":
            return None
        if session.paused_at:
            session.paused_ms += int((now - session.paused_at).total_seconds() * 1000)
        session.status, session.paused_at = "live", None
        return session_out(session), mod.record(
            db, ctx, "system", "Host resumed the stream", audit="live.broadcast.resume",
            target_type="broadcast_session", target_id=session.id)

    out = await mod.tx(work)
    if not out:
        return "The broadcast isn't paused"
    await bus.state_set(ctx.event_id, {"status": "live"})
    return [("broadcast", "broadcast.update", out[0]), ("activity", "activity.new", out[1])]


def _stop_with_nothing_on_air(db, ctx, ev, now, closed: bool) -> tuple[dict, bool]:
    """Emergency stop when no broadcast session is open. Returns (activity note, was_live).

    Usually nothing was on air, and the event is left exactly as it was: it can still go live.
    But an event can also be stranded at live/degraded with no session, because retiring a dead
    session (_retire_stale_session) deliberately leaves Event.status alone. Viewers then see a
    live event nobody is sending, and End Event is unavailable. The host pressing Emergency stop
    there is asking for that event to end, so it ends as it would have with its session open."""
    was_live = ev is not None and ev.status in ("live", "degraded")
    if was_live:
        ev.status = "ended"
        ev.end_time = ev.end_time or now
    text = ("Host triggered an emergency stop. No broadcast was running, but the event was "
            "still marked live, so it was ended" if was_live
            else "Host triggered an emergency stop while nothing was on air")
    return mod.record(
        db, ctx, "system", text, audit="live.broadcast.emergency_stop",
        target_type="event", target_id=ctx.event_id,
        meta={"room_closed": closed, "on_air": False, "event_ended": was_live}), was_live


async def _end(ctx, payload, emergency: bool = False):
    """End the broadcast. Emergency stop additionally kills the room, so every participant
    is disconnected rather than left publishing into a stream nobody is watching."""
    now = datetime.now(timezone.utc)
    reason = "emergency_stop" if emergency else "host"

    # Stop the recording first: a file that keeps rolling after the room dies is a corrupted
    # file. Returns None when nothing was rolling, so no pre-check query is needed.
    stopped = await _stop_recording_rows(ctx, now)
    closed = await livekit.close_room(ctx.room) if emergency else False

    def work(db):
        ev = db.get(Event, ctx.event_id)
        session = _current_session(db, ctx)
        if session is None and emergency and ev is not None:
            # Look again with the event locked, so a colleague's Go Live or End committing at
            # this moment is seen for what it is rather than taken for a leftover "live".
            db.refresh(ev, with_for_update={"key_share": True})
            session = _current_session(db, ctx)
        if session is None:
            return None if not emergency else (None, *_stop_with_nothing_on_air(db, ctx, ev, now, closed))
        if session.status == "paused" and session.paused_at:
            session.paused_ms += int((now - session.paused_at).total_seconds() * 1000)
        session.status, session.ended_at, session.paused_at = "ended", now, None
        session.ended_reason = reason
        media_notify_ended(db, session)
        # Reuse the event lifecycle guard: "ended" is only legal from "live" or "degraded"
        # (crud.event.status_transition_error already allows degraded -> ended; this is the
        # write-back that was missing — without it, ending a degraded event left Event.status
        # stuck on "degraded" forever).
        if ev is not None and ev.status in ("live", "degraded"):
            ev.status = "ended"
            ev.end_time = ev.end_time or now
        text = "Host triggered an emergency stop" if emergency else "Host ended the stream"
        return session_out(session), mod.record(
            db, ctx, "system", text, audit=f"live.broadcast.{reason}",
            target_type="broadcast_session", target_id=session.id,
            meta={"room_closed": closed})

    out = await mod.tx(work)
    if out is None:
        return "There's no broadcast to end"
    if out[0] is None:
        # Emergency stop with no broadcast running. The countdown is gone and closing the room
        # was attempted above, so it DID stop everything there was: say so, rather than answer a
        # panic button with an error. That the room was closed is only said when it was.
        _, note, was_live = out
        if not was_live:
            await bus.state_set(ctx.event_id, {"countdown_until": None})
            return [("broadcast", "broadcast.stopped", {
                "message": "Nothing was on air. " + (
                    "The room was closed and any countdown cancelled." if closed
                    else "Any countdown was cancelled.")}),
                ("activity", "activity.new", note)]
        await bus.state_set(ctx.event_id, {"status": "ended", "countdown_until": None})
        return [("broadcast", "broadcast.update", {
                    "status": "ended", "ended_at": _iso(now), "ended_reason": reason}),
                ("broadcast", "broadcast.stopped", {
                    "message": "The event was marked live, but no broadcast was running. "
                               "It has been ended" + (
                                   " and the room was closed." if closed else ".")}),
                ("activity", "activity.new", note)]
    try:
        final_summary = await bus.session_finalize(
            ctx.event_id, end_time=now.timestamp(), broadcast_start_ts=out[0].get("started_at"))
        if final_summary and final_summary.get("measured"):
            def persist_summary(db):
                sess = db.get(BroadcastSession, uuid.UUID(out[0]["id"]))
                if not sess:
                    return
                sess.settings = {**(sess.settings or {}), "analytics_summary": final_summary}
                # The durable peak, which until now ONLY the 15s sampler ever wrote. A run
                # the sampler could not observe — it skips its tick whenever presence is
                # unreadable, and a short broadcast can begin and end between two ticks —
                # left peak_viewers at 0 permanently, and that column is what the
                # organization dashboard's peak cards read. Raised, never lowered: if the
                # sampler saw a higher concurrent figure than the final ledger, its
                # observation is the real one.
                measured_peak = int(final_summary.get("peak_concurrent") or 0)
                if measured_peak > (sess.peak_viewers or 0):
                    sess.peak_viewers = measured_peak
            await mod.tx(persist_summary)
    except Exception:
        # Never fatal: the broadcast HAS ended and the host must not be told otherwise.
        # But no longer silent — this is the step that makes a finished session's audience
        # figures durable, so losing it is precisely how an event reads 0 afterwards.
        log.exception("analytics finalization failed for event %s; this session's watch "
                      "time and peak may not have been recorded", ctx.event_id)
    # A countdown must not outlive the stop: it would put the event straight back on air.
    await bus.state_set(ctx.event_id, {"status": "ended", "countdown_until": None})
    await mod.tx(lambda db: webhooks.enqueue(db, ctx.org_id, "session.ended", {
        "event_id": str(ctx.event_id), "session_id": out[0]["id"], "reason": reason,
    }))
    frames = [("broadcast", "broadcast.update", out[0]), ("activity", "activity.new", out[1])]
    # So the console's recording panel reflects the auto-stop, not just the broadcast end —
    # one frame per row (both paths under dual recording, see _recording_start).
    frames.extend(("recording", "recording.update", r) for r in stopped)
    return frames


# Skip the "nobody's publishing" check for this long after go-live, so the normal camera/
# mic warm-up (a host clicking Go Live before their tracks finish publishing) is never
# mistaken for a dropped connection. Chosen well above useLiveKitPublish.js's own retry
# window (~46s over 5 backoff attempts), so a transient client-side reconnect resolves
# before the server would ever consider degrading the event over it.
DEGRADE_GRACE_SECONDS = 20


async def mark_degraded(event_id: str, org_id: str, reason: str) -> bool:
    """Persist that a live event's media has genuinely stopped flowing — the fix for the
    audit finding that a producer disconnect was only ever pushed to the ephemeral Redis/bus
    'broadcast.health' event and never written to Postgres, leaving Event.status == "live"
    indefinitely. BroadcastSession.status is deliberately left untouched: the session is
    still open, just unhealthy, the same "session survives, a sub-field moves" shape _pause
    already uses. A no-op (returns False) unless the event is currently "live", so this is
    safe to call on every unhealthy sampler tick without double-writing or racing a normal
    End (which can only end a "live" or "degraded" event — see _end)."""
    def work(db):
        ev = db.get(Event, uuid.UUID(event_id))
        if ev is None or ev.status != "live":
            return False
        ev.status = "degraded"
        return True

    changed = await mod.tx(work)
    if changed:
        log.warning("event %s (org %s) marked degraded: %s", event_id, org_id, reason)
        # The durable state change above is the actual fix and has already committed — a
        # Redis/bus hiccup notifying consoles of it must not make this call look like it
        # failed (the sampler's caller would otherwise retry mark_degraded on an event that's
        # already correctly "degraded" in Postgres, achieving nothing) or crash the sampler's
        # loop over the OTHER open sessions in the same tick.
        try:
            await mod.feed_activity(event_id, "system", f"Media dropped — {reason}",
                                    actor="system", persist=True)
            await bus.publish(event_id, "broadcast", "broadcast.health", {
                "level": "down", "issues": [reason], "recovering": True, "event_status": "degraded",
            })
        except Exception:  # noqa: BLE001 — the DB write already succeeded; a notify failure is not fatal
            log.exception("event %s: degraded state persisted, but notifying consoles failed", event_id)
    return changed


async def mark_recovered(event_id: str, org_id: str) -> bool:
    """Symmetric recovery: Event.status "degraded" -> "live". A no-op unless currently
    degraded, so callers (the sampler, and _golive's reconnect path) can call it
    unconditionally whenever media looks healthy again."""
    def work(db):
        ev = db.get(Event, uuid.UUID(event_id))
        if ev is None or ev.status != "degraded":
            return False
        ev.status = "live"
        return True

    changed = await mod.tx(work)
    if changed:
        log.info("event %s (org %s) recovered from degraded", event_id, org_id)
        try:
            await mod.feed_activity(event_id, "system", "Media recovered", actor="system", persist=True)
            await bus.publish(event_id, "broadcast", "broadcast.health", {
                "level": "ok", "issues": [], "recovering": False, "event_status": "live",
            })
        except Exception:  # noqa: BLE001 — same reasoning as mark_degraded's own try/except
            log.exception("event %s: recovery persisted, but notifying consoles failed", event_id)
    return changed


# ── authoritative media publication state ─────────────────────────────────────
# The audit's core objection: "Go Live clicked -> backend says LIVE -> LiveKit publishing
# fails -> event remains LIVE." _golive below cannot itself wait for the browser to finish
# publishing (the click and the publish happen on opposite sides of a socket, and the room
# has to exist before a publisher can join it), so the fix is the escape hatch the audit
# allows: a SEPARATE, authoritative media-publication state, persisted independently of the
# lifecycle status and exposed to viewers.
#
# Where it lives: the bus (services/bus.state_*), not a new BroadcastSession column. It is
# hot, per-session, rewritten every few seconds, and already rehydratable — exactly what the
# bus is for — and it needs no migration, so a deploy can't leave a declared column missing
# from the database. The DURABLE half of the same fact is Event.status "degraded", which
# mark_degraded/mark_recovered already persist and routers/events.py already exposes to
# viewers as media_status.
MEDIA_PUBLISHING_KEY = "media_publishing"
MEDIA_PUBLISHING_AT_KEY = "media_publishing_at"


async def media_publishing_get(event_id) -> bool | None:
    """The producer's last verified publication report, or None if it has never reported.

    None is NOT False: an event whose host console predates this reporting (or whose socket
    hasn't delivered a report yet) must fall back to the webhook-driven presence signal
    rather than be declared down on the strength of a report that never arrived.
    """
    state = await bus.state_get(event_id)
    value = state.get(MEDIA_PUBLISHING_KEY)
    return None if value is None else bool(value)


async def _media_state(ctx, payload):
    """The producer telling us what it ACTUALLY has published.

    Sent by the host console whenever hooks/useLiveKitPublish.js's verified `publishing`
    changes — that value is derived from room.localParticipant.videoTrackPublications /
    audioTrackPublications, i.e. publications LiveKit acked, never from "the host clicked Go
    Live" or "the local preview is on screen". A host watching their own camera proves
    nothing about publication, which is precisely why this exists.

    Writes the bus state, then reconciles the durable Event.status through the SAME
    mark_degraded/mark_recovered pair the sampler uses — so there is one recovery path, not
    two. The DEGRADE_GRACE_SECONDS window is honoured here too: a report of "not publishing"
    arriving during the normal camera warm-up right after go-live must not degrade the event.
    """
    publishing = bool(payload.get("publishing"))
    now = datetime.now(timezone.utc)
    await bus.state_set(ctx.event_id, {
        MEDIA_PUBLISHING_KEY: publishing,
        MEDIA_PUBLISHING_AT_KEY: now.isoformat(),
    })

    state = await bus.state_get(ctx.event_id)
    if state.get("status") != "live":
        # Nothing to reconcile for a preview/paused/ended session.
        return [("broadcast", "broadcast.media_state", {
            "publishing": publishing,
            "video": bool(payload.get("video")),
            "audio": bool(payload.get("audio")),
        })]

    if publishing:
        await mark_recovered(str(ctx.event_id), str(ctx.org_id))
    else:
        def _started_at(db):
            session = _current_session(db, ctx)
            return session.started_at if session else None

        started = await mod.tx(_started_at)
        past_grace = started is None or (now - started).total_seconds() > DEGRADE_GRACE_SECONDS
        if past_grace:
            await mark_degraded(str(ctx.event_id), str(ctx.org_id),
                               "The producer reports no media is being published")

    return [("broadcast", "broadcast.media_state", {
        "publishing": publishing,
        "video": bool(payload.get("video")),
        "audio": bool(payload.get("audio")),
    })]


async def _preview(ctx, payload):
    """Preview before going live: reserve the room so the host can check camera/mic against
    real infrastructure. No session row — nothing has been broadcast yet.

    Never demotes a broadcast that is already on air. This used to write status="preview"
    unconditionally — into the SHARED bus state, and out to every console on the event — so a
    host who hit the Preview key mid-broadcast (or whose console armed the preview for any
    other reason) knocked their own live broadcast back to "preview" everywhere. On the
    client that flipped `live` false, which is exactly what hooks/useLiveKitPublish.js gates
    `enabled` on, so the publisher tore itself down and viewers lost audio and video while
    the host was still sitting there apparently live. Reserving a room and minting a token
    are both safe while live; only the status write was ever the problem, so only it is
    conditional.
    """
    enforced = await livekit.ensure_room(ctx.room)
    state = await bus.state_get(ctx.event_id)
    status = state.get("status")
    if status not in ("live", "paused"):
        state = await bus.state_set(ctx.event_id, {"status": "preview"})
        status = "preview"
    return [("broadcast", "broadcast.preview", {
        "status": status, "enforced": enforced,
        "settings": state.get("settings", DEFAULT_SETTINGS),
        # Consumed by hooks/useLiveKitPublish.js: the host studio connects and publishes the
        # already-acquired camera/mic tracks with this token once the broadcast goes live.
        # secondary(..., "host"): this is the host's SECOND simultaneous LiveKit connection
        # for this event whenever they also visit the public watch page as a signed-in org
        # member (routers/events.py's watch_event, identity=str(user.id), same as this
        # ctx.identity) — tagging it is what stops the two from evicting each other via
        # LiveKit's one-connection-per-identity rule (see services/livekit.py's secondary/
        # primary docstring).
        "publish_token": livekit.create_stream_token(livekit.secondary(ctx.identity, "host"), ctx.room, True)
        if livekit.configured() else None,
        "livekit_url": livekit.settings.LIVEKIT_URL or None,
    })]


async def _countdown(ctx, payload):
    """Shared go-live countdown. Ephemeral: every console counts down off one server
    deadline rather than each running its own timer and drifting apart."""
    seconds = max(0, min(int(payload.get("seconds") or 10), 600))
    deadline = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    await bus.state_set(ctx.event_id, {"countdown_until": deadline.isoformat()})
    return [("broadcast", "broadcast.countdown", {"until": deadline.isoformat(), "seconds": seconds})]


async def _settings(ctx, payload):
    ceiling = await mod.tx(lambda db: platform_settings.max_bitrate_kbps(db))
    patch = clean_settings(payload.get("settings") or payload, max_bitrate_kbps=ceiling)
    if not patch:
        return "No recognised settings in that request"
    # No category gate here any more: a memorial host may toggle chat/Q&A/polls/raise-hand/
    # reactions mid-broadcast exactly like any other host. _seed_settings likewise carries the
    # saved configuration through instead of clamping it.
    merged = await _apply_settings(ctx, patch)
    changed = ", ".join(f"{k}={patch[k]}" for k in sorted(patch))
    act = await mod.tx(lambda db: mod.record(
        db, ctx, "system", f"Host changed live settings ({changed})",
        audit="live.broadcast.settings", target_type="broadcast_session", meta=patch))
    return [("broadcast", "settings.update", {"settings": merged, "changed": patch}),
            ("activity", "activity.new", act)]


# ── recording ─────────────────────────────────────────────────────────────────

async def _stop_recording_rows(ctx, now) -> list[dict]:
    """Close out every active recording row (one, or two under dual recording — see
    _recording_start) and stop each egress independently. Shared by the explicit stop
    action and by ending the broadcast. A dual-recording pair is never assumed to succeed
    or fail together: each row's own stop_recording() result and error are its own."""
    active = await mod.tx(lambda db: [(str(r.id), r.egress_id) for r in _current_recordings(db, ctx)])
    if not active:
        return []
    errors = {rid: (await livekit.stop_recording(egress_id) if egress_id else None) for rid, egress_id in active}

    def work(db):
        rows, last = [], None
        for rid, _ in active:
            r = db.get(LiveRecording, uuid.UUID(rid))
            if r is None:
                continue
            if r.status == "paused" and r.paused_at:
                r.paused_ms += int((now - r.paused_at).total_seconds() * 1000)
            # "processing", not "stopped". Clicking stop ends the CAPTURE; the egress worker
            # then finalises the container and uploads it, which takes real time and can
            # fail. Writing "stopped" here claimed the recording was done the instant the
            # host let go of the button, so the library listed a row whose object did not
            # exist yet (or ever) and handed out a signed URL to nothing.
            #
            # record_egress_result below is the only thing that may write a terminal state,
            # because LiveKit is the only party that knows whether the file landed. A row
            # with no egress_id never had a job to wait on, so it goes terminal immediately.
            terminal = "stopped" if not r.egress_id else "processing"
            r.status, r.stopped_at, r.paused_at = terminal, now, None
            if errors.get(rid):
                r.error = errors[rid]
            rows.append(recording_out(r))
            last = r
        if last is not None:
            # One notice per capture, not per path: notify_stopped resolves the capture
            # group and returns early while any sibling path is still running.
            recording_comms_notify_stopped(db, last)
        return rows

    return await mod.tx(work)


async def _recording_start(ctx, payload):
    now = datetime.now(timezone.utc)
    state = await bus.state_get(ctx.event_id)
    settings = state.get("settings") or DEFAULT_SETTINGS
    quality = payload.get("quality") if payload.get("quality") in RESOLUTIONS else settings.get("recording_quality", "1080p")

    existing = await mod.tx(lambda db: bool(_current_recordings(db, ctx)))
    if existing:
        return "A recording is already running"

    # _current_recordings is scoped to the CURRENT session, so a row orphaned by an earlier
    # session that crashed mid-recording (never reached "stopped"/"failed") won't show up
    # above but would still sit there forever as a false "recording" in the org's history and
    # confuse anything that scans by event_id alone. Reconcile it now, on the natural trigger
    # of someone actually trying to record again — logged so an operator can see it happened.
    orphaned = await mod.tx(lambda db: [str(r.id) for r in db.scalars(
        select(LiveRecording).where(
            LiveRecording.event_id == ctx.event_id, LiveRecording.org_id == ctx.org_id,
            LiveRecording.status.in_(("recording", "paused")),
        )
    ).all()])
    if orphaned:
        def _fail_orphans(db):
            for rid in orphaned:
                r = db.get(LiveRecording, uuid.UUID(rid))
                if r is not None and r.status in ("recording", "paused"):
                    r.status, r.error = "failed", "Orphaned from a previous broadcast session"
        await mod.tx(_fail_orphans)
        log.warning("event %s: %d orphaned recording row(s) marked failed before starting a new one",
                    ctx.event_id, len(orphaned))

    if not await mod.tx(lambda db: _feature_enabled(db, "recordings_enabled", default=True)):
        return "Recording is temporarily disabled platform-wide — contact support"

    dual = await mod.tx(lambda db: commercial_crud.dual_recording_required(db, db.get(Event, ctx.event_id)))
    # Doc Section 14.1/17: R2/R3 events require two INDEPENDENT recording paths — same room,
    # two separate egress jobs, two separate rows/files — so a recorder failure on one never
    # means total loss. An ordinary event (dual False) keeps the exact single-row path this
    # always had.
    # A specific diagnosis (bad/missing GCS credential vs. a generic LiveKit error) so the
    # host sees the true cause instead of a bare "LiveKit egress unavailable" — the audit
    # found this env's own GCS_CREDENTIALS_PATH pointed at a Console URL, not a key file,
    # and the only visible symptom was a silently-uncaptured recording.
    gcs_error = livekit.gcs_config_error()
    # A configured credential that cannot be used means no file can reach the bucket, so no
    # egress is started at all: recording a whole event into nothing is worse than a clear
    # refusal the host sees immediately. See livekit.gcs_upload_blocked for why an UNSET
    # credential is not treated the same way.
    blocked = livekit.gcs_upload_blocked()

    roles = ("primary", "secondary") if dual else (None,)
    paths = []
    for role in roles:
        suffix = f"-{role}" if role else ""
        filepath = f"zoikostream/{ctx.org_id}/{ctx.event_id}/{int(now.timestamp())}{suffix}.mp4"
        paths.append((role, filepath))

    def reserve(db):
        org = db.scalar(
            select(Organization).where(Organization.id == ctx.org_id).with_for_update()
        )
        if org is None:
            return None, "Storage quota is unavailable for this organization"
        if _current_recordings(db, ctx):
            return None, "A recording is already running"

        from . import org as org_svc
        quota = org_svc.effective_storage_quota(db, ctx.org_id)
        if not quota["configured"]:
            return None, "Recording is unavailable until a storage quota is configured for this organization"
        limit = quota["limit"]
        used = float(org.storage_used_gb or 0)
        if limit is not None and used >= limit:
            return None, "Storage quota reached — remove stored recordings or contact your administrator"

        if limit is not None:
            active = db.scalars(
                select(LiveRecording)
                .where(
                    LiveRecording.org_id == ctx.org_id,
                    LiveRecording.status.in_(("recording", "paused")),
                )
                .with_for_update()
            ).all()
            if active:
                return None, (
                    "Another recording is using this organization's remaining storage headroom; "
                    "wait for it to finish before starting another"
                )

        session = _current_session(db, ctx)
        reservation_ids = []
        for role, _filepath in paths:
            row = LiveRecording(
                event_id=ctx.event_id, org_id=ctx.org_id,
                status="recording", quality=quality, role=role, started_at=now,
                enforced=False, auto_upload=bool(settings.get("auto_upload", True)),
                created_by=ctx.user_id,
            )
            if session:
                row.session_id = session.id
            db.add(row)
            db.flush()
            reservation_ids.append(str(row.id))
        return reservation_ids, None

    reservation_ids, reservation_error = await mod.tx(reserve)
    if reservation_error:
        return reservation_error
    if reservation_ids is None:
        raise RuntimeError("Storage reservation returned neither IDs nor an error")

    started: list[tuple[str, str, str | None, str | None]] = []
    for (_role, filepath), recording_id in zip(paths, reservation_ids):
        if blocked:
            egress_id, error = None, blocked
            log.warning("event %s: recording not started — storage misconfigured: %s",
                        ctx.event_id, blocked)
        else:
            egress_id, error = await livekit.start_recording(ctx.room, quality, filepath)
            if egress_id is None and gcs_error:
                error = gcs_error
                log.warning("event %s: recording start not captured — %s", ctx.event_id, gcs_error)
        started.append((recording_id, filepath, egress_id, error))

    def finalize_start(db):
        rows = []
        session = _current_session(db, ctx)
        for recording_id, filepath, egress_id, error in started:
            # A path with no egress_id is NOT recording — LiveKit refused or never answered,
            # so nothing is being captured. It used to be written as status="recording"
            # anyway, which had three consequences, all of them wrong:
            #   * _current_recordings counted it as live, so the host's NEXT click came back
            #     "A recording is already running" and they could never retry;
            #   * the console showed a running timer for a file that did not exist;
            #   * it sat in the org's history as a recording that was never made.
            # The placeholder is terminalized now, with the provider's message attached.
            # The attempt is still persisted for diagnostics, but is no longer treated as
            # in-flight or as a captured file.
            captured_path = bool(egress_id)
            r = db.get(LiveRecording, uuid.UUID(recording_id))
            if r is None:
                raise RuntimeError("Recording quota reservation disappeared before finalization")
            r.status = "recording" if captured_path else "failed"
            r.egress_id = egress_id
            r.stopped_at = None if captured_path else now
            r.enforced = captured_path
            r.error = error
            r.file_url = filepath if egress_id else None
            if session:
                r.session_id = session.id
            rows.append(r)
        captured = sum(1 for r in rows if r.enforced)
        note = (
            "Recording started" if captured == len(rows) and len(rows) == 1 else
            "Recording started (both paths captured)" if captured == len(rows) else
            f"Recording started (only {captured} of {len(rows)} path(s) captured — check LiveKit egress)" if captured else
            "Recording started (not captured — LiveKit egress unavailable)"
        )
        act = mod.record(db, ctx, "recording", note, audit="live.recording.start",
                         target_type="live_recording", target_id=rows[0].id,
                         meta={"quality": quality, "enforced": captured == len(rows), "dual": dual})
        # Committed first, announced second. The notice also establishes the capture's
        # health baseline, so a later path loss is a detectable transition rather than a
        # comparison against None.
        out = [recording_out(r) for r in rows]
        recording_comms_notify_started(db, rows[0])
        return out, act, captured

    recs, act, captured = await mod.tx(finalize_start)
    envelopes = [("recording", "recording.update", r) for r in recs] + [("activity", "activity.new", act)]
    if not captured:
        # Nothing was captured on any path. The host must learn that NOW, on the click that
        # failed, instead of discovering it in Event Details after the event. The console
        # already listens on this channel (hooks/useLiveEvent.js surfaces it as a toast) —
        # the server simply never published it, so a failed start was silent.
        #
        # An envelope rather than a returned error string on purpose: a string short-circuits
        # mod.dispatch and would suppress the recording.update above, leaving the console with
        # no row to reconcile against and its own state untouched.
        first_error = next((e for (_rid, _fp, _eid, e) in started if e), None)
        envelopes.append(("recording", "recording.error", {
            "message": f"Recording could not start — {first_error}" if first_error
                       else "Recording could not start — LiveKit egress did not accept the job.",
            "event_id": str(ctx.event_id),
        }))
    return envelopes


async def _recording_pause(ctx, payload, resume: bool = False):
    now = datetime.now(timezone.utc)

    def work(db):
        recs = _current_recordings(db, ctx)
        updated = []
        for r in recs:
            if resume:
                if r.status != "paused":
                    continue
                if r.paused_at:
                    r.paused_ms += int((now - r.paused_at).total_seconds() * 1000)
                r.status, r.paused_at = "recording", None
            else:
                if r.status != "recording":
                    continue
                r.status, r.paused_at = "paused", now
            updated.append(r)
        if not updated:
            return None
        verb = "resumed" if resume else "paused"
        text = f"Recording {verb}" if len(updated) == 1 else f"Recording {verb} (both paths)"
        act = mod.record(db, ctx, "recording", text, audit=f"live.recording.{verb}",
                         target_type="live_recording", target_id=updated[0].id)
        return [recording_out(r) for r in updated], act

    out = await mod.tx(work)
    if not out:
        return "No recording in that state"
    # ponytail: pause/resume is bookkeeping on OUR row(s) — LiveKit egress has no pause API,
    # so the captured file keeps rolling. The timer and logs reflect the host's intent;
    # trimming happens in post. Split into two egresses if a real gap is ever required.
    rows, act = out
    return [("recording", "recording.update", r) for r in rows] + [("activity", "activity.new", act)]


async def _recording_stop(ctx, payload):
    now = datetime.now(timezone.utc)
    stopped = await _stop_recording_rows(ctx, now)
    if not stopped:
        return "No recording is running"
    text = "Recording stopped" if len(stopped) == 1 else "Recording stopped (both paths)"
    act = await mod.tx(lambda db: mod.record(db, ctx, "recording", text,
                                             audit="live.recording.stop",
                                             target_type="live_recording", target_id=uuid.UUID(stopped[0]["id"])))
    return [("recording", "recording.update", r) for r in stopped] + [("activity", "activity.new", act)]


# ── stage management ──────────────────────────────────────────────────────────
# Roles, mute, stage in/out, remove and ban already exist as participant.* actions in the
# moderator console and are reused as-is. Only what the host console adds lives here.

async def _stage_media(ctx, payload, kind: str):
    """Force a participant's camera or screen share off (or allow it back on). LiveKit's
    publish permission is the real lever, so revoking it is what actually stops a track.

    Audit fix: presence's camera_allowed/share_allowed used to be written unconditionally —
    the same "state persisted as if it succeeded" bug already fixed for contributor
    bring_live/mute/remove/standby. If LiveKit didn't actually apply the change, presence
    now keeps its PRIOR value (not a fabricated new one) instead of showing "camera off"
    for a participant who can still actually publish."""
    identity = str(payload.get("identity") or "")
    if not identity:
        return []
    allowed = bool(payload.get("allowed", True))
    enforced = await livekit.set_stage(ctx.room, identity, allowed)
    field = "camera_allowed" if kind == "camera" else "share_allowed"
    if enforced:
        rec = await bus.presence_upsert(ctx.event_id, identity, {field: allowed})
    else:
        log.warning("stage.%s(%s) not enforced by LiveKit for %s on event %s — presence left unchanged",
                    kind, allowed, identity, ctx.event_id)
        rec = await bus.presence_upsert(ctx.event_id, identity, {})  # unchanged; just re-read for `name` below
    name = rec.get("name") or identity
    verb = "enabled" if allowed else "disabled"
    act = await mod.tx(lambda db: mod.record(
        db, ctx, "mod", f"{name}'s {kind} was {verb} by the host",
        audit=f"live.stage.{kind}", target_type="participant", target_id=identity,
        meta={"allowed": allowed, "enforced_in_livekit": enforced}))
    return [("participants", "participant.update", rec), ("activity", "activity.new", act),
            ("moderator", "action.result", {"op": f"stage.{kind}", "identity": identity,
                                            "enforced": enforced})]


async def _stage_admit(ctx, payload):
    """Waiting-room decision. Admit clears the flag; deny removes the person."""
    identity = str(payload.get("identity") or "")
    if not identity:
        return []
    admit = bool(payload.get("admit", True))
    if admit:
        rec = await bus.presence_upsert(ctx.event_id, identity, {"waiting": False})
        frames = [("participants", "participant.update", rec),
                  ("stage", "waiting.admitted", {"identity": identity})]
    else:
        # Audit fix: the LiveKit removal result was previously discarded entirely — presence
        # was always cleared, so a denied visitor whom LiveKit failed to actually remove
        # (unconfigured/unreachable) vanished from the roster while still connected to the
        # room's media. Only drop them from presence once LiveKit confirms the removal.
        enforced = await livekit.remove_participant(ctx.room, identity)
        if not enforced:
            log.warning("waiting-room deny not enforced by LiveKit for %s on event %s",
                        identity, ctx.event_id)
            return [("moderator", "action.result",
                    {"op": "stage.deny", "identity": identity, "enforced": False})]
        rec = await bus.presence_remove(ctx.event_id, identity) or {"identity": identity}
        frames = [("participants", "participant.leave", rec),
                  ("stage", "waiting.denied", {"identity": identity})]
    name = rec.get("name") or identity
    act = await mod.tx(lambda db: mod.record(
        db, ctx, "mod", f"{name} was {'admitted from' if admit else 'denied at'} the waiting room",
        audit="live.stage.admit", target_type="participant", target_id=identity,
        meta={"admit": admit}))
    return [*frames, ("activity", "activity.new", act)]


async def _stage_admit_all(ctx, payload):
    """One click for the common case: a queue built up while the host was talking."""
    waiting = [p for p in await bus.presence_all(ctx.event_id) if p.get("waiting")]
    frames = []
    for p in waiting:
        rec = await bus.presence_upsert(ctx.event_id, p["identity"], {"waiting": False})
        frames.append(("participants", "participant.update", rec))
    act = await mod.tx(lambda db: mod.record(
        db, ctx, "mod", f"Host admitted {len(waiting)} waiting attendee(s)",
        audit="live.stage.admit_all", target_type="participant", meta={"count": len(waiting)}))
    return [*frames, ("stage", "waiting.cleared", {"count": len(waiting)}),
            ("activity", "activity.new", act)]


async def _stage_mute_all(ctx, payload):
    """Mute everyone who isn't running the show — the single most-used host control.

    Audit fix: each target's mute result used to be discarded — presence always flipped to
    muted:true regardless, so a participant LiveKit failed to actually mute showed as
    silenced in the console while still audible. Presence now only flips for the targets
    LiveKit confirmed; the rest are logged and counted separately in the activity note so a
    host isn't left thinking the whole room went quiet when part of it didn't."""
    people = await bus.presence_all(ctx.event_id)
    # "Mute all except staff." Presence labels every staff connection "host" now that the
    # moderator role is retired (routers/live.py), so that single value IS the staff set —
    # the old ("host", "moderator") tuple would silently stop excluding anyone the day
    # presence stopped emitting the second label.
    targets = [p for p in people
               if p.get("role") != "host" and not p.get("muted")]
    frames = []
    failed = 0
    for p in targets:
        # MUTE_NO_TRACKS is not a failure for mute-all: somebody publishing nothing is
        # already silent, which is exactly the state this action wants them in.
        outcome = await livekit.mute_participant(ctx.room, p["identity"], True)
        if outcome == livekit.MUTE_FAILED:
            failed += 1
            log.warning("mute_all: not enforced by LiveKit for %s on event %s", p["identity"], ctx.event_id)
            continue
        rec = await bus.presence_upsert(ctx.event_id, p["identity"], {"muted": True})
        frames.append(("participants", "participant.update", rec))
    muted = len(targets) - failed
    note = f"Host muted {muted} participant(s)" + (f" ({failed} could not be enforced)" if failed else "")
    act = await mod.tx(lambda db: mod.record(
        db, ctx, "mod", note,
        audit="live.stage.mute_all", target_type="participant",
        meta={"count": muted, "failed": failed}))
    return [*frames, ("activity", "activity.new", act)]


# ── analytics ─────────────────────────────────────────────────────────────────

# Minimal UA classification — no dependency, and only the three facts the console shows.
# Anything unrecognised is "Unknown", never guessed into a bucket.
_MOBILE = re.compile(r"iphone|ipod|android.*mobile|windows phone", re.I)
_TABLET = re.compile(r"ipad|android(?!.*mobile)|tablet", re.I)
_PLATFORMS = ((r"windows nt", "Windows"), (r"iphone|ipad|ipod", "iOS"), (r"mac os x", "macOS"),
              (r"android", "Android"), (r"cros", "ChromeOS"), (r"linux", "Linux"))
_BROWSERS = ((r"edg/", "Edge"), (r"opr/|opera", "Opera"), (r"chrome/|crios", "Chrome"),
             (r"firefox/|fxios", "Firefox"), (r"safari/", "Safari"))


def classify_ua(ua: str | None) -> dict:
    ua = ua or ""
    device = "Mobile" if _MOBILE.search(ua) else "Tablet" if _TABLET.search(ua) else "Desktop" if ua else "Unknown"
    def first(pairs):
        for pattern, label in pairs:
            if re.search(pattern, ua, re.I):
                return label
        return "Unknown"
    return {"device": device, "platform": first(_PLATFORMS), "browser": first(_BROWSERS)}


def _distribution(people: list[dict], key: str) -> list[dict]:
    counts: dict[str, int] = {}
    for p in people:
        counts[p.get(key) or "Unknown"] = counts.get(p.get(key) or "Unknown", 0) + 1
    return [{"label": k, "value": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]


def _split(people: list[dict]) -> dict:
    """Presence -> the counters the header and KPI row show. One pass, real records."""
    active = [p for p in people if not p.get("waiting")]
    return {
        "participants": len(active),
        "waiting": len(people) - len(active),
        "viewers": sum(1 for p in active if (p.get("role") or "viewer") == "viewer"),
        "speakers": sum(1 for p in active if p.get("role") == "speaker" or p.get("on_stage")),
        # "moderators" used to be counted here. The role was retired and routers/live.py now
        # labels every staff connection "host", so the count could only ever have been 0 —
        # a permanently-zero readout in the console header is worse than no readout.
        "hosts": sum(1 for p in active if p.get("role") == "host"),
        "hands": sum(1 for p in active if p.get("hand")),
        "poor_connections": sum(1 for p in active if p.get("quality") in ("poor", "lost")),
        "publishing": sum(1 for p in active if p.get("publishing")),
    }


def _watch_seconds(people: list[dict], now_ts: float) -> int | None:
    """Mean time-in-room of viewers currently connected, from real join timestamps."""
    from .watch_time import calculate_viewer_watch_time
    res = calculate_viewer_watch_time(people, now_ts=now_ts)
    return res.get("average_watch_seconds")


def engagement_score(counts: dict, peak: int) -> int:
    """Weighted interactions per viewer, capped at 100.

    score = 100 * (messages + 2*questions + 3*poll_votes + reactions) / (5 * peak_viewers)

    Questions and votes weigh more than chat because they cost the viewer more effort. The
    divisor treats "5 weighted interactions per viewer" as a fully-engaged room. It's a
    heuristic and it is written down here so nobody mistakes it for a measurement.
    """
    if peak <= 0:
        return 0
    weighted = counts.get("messages", 0) + 2 * counts.get("questions", 0) \
        + 3 * counts.get("poll_votes", 0) + counts.get("reactions", 0)
    return max(0, min(100, round(100 * weighted / (5 * peak))))


def _counts(db, event_id, org_id, since=None) -> dict:
    """Interaction totals from real rows. `since` narrows to a window (for chat rate)."""
    def count(model, *extra):
        stmt = select(func.count()).select_from(model).where(
            model.event_id == event_id, model.org_id == org_id, *extra)
        if since is not None:
            stmt = stmt.where(model.created_at >= since)
        return db.scalar(stmt) or 0

    messages = count(LiveMessage, LiveMessage.status != "deleted")
    questions = count(LiveQuestion)
    polls = db.scalars(select(LivePoll).where(LivePoll.event_id == event_id,
                                             LivePoll.org_id == org_id)).all()
    poll_votes = sum(o.get("votes", 0) for p in polls for o in (p.options or []))
    # Reactions are a JSON map per message; summing needs the rows. Bounded by HISTORY.
    reaction_rows = db.scalars(
        select(LiveMessage.reactions).where(LiveMessage.event_id == event_id,
                                           LiveMessage.org_id == org_id,
                                           LiveMessage.reactions.isnot(None))
    ).all()
    reactions = sum(
        sum(
            v if isinstance(v, (int, float)) else (v.get("count", 0) if isinstance(v, dict) else len(v) if isinstance(v, list) else 0)
            for v in r.values()
        )
        for r in reaction_rows
        if isinstance(r, dict)
    )
    return {"messages": messages, "questions": questions, "poll_votes": poll_votes,
            "reactions": reactions, "polls": len(polls)}


def _interaction_totals(counts: dict, peak: int) -> dict:
    """The cumulative interaction tiles, shared by analytics_now (connect snapshot) and the
    sampler's analytics.tick. The tick used to carry only `engagement`, and useLiveEvent.js
    merges a tick over the previous block — so Questions / Reactions / Poll votes / turnout
    stayed frozen at whatever they were when the console connected, while Engagement (from
    the same fresh counts) moved. One builder so the two payloads cannot drift again.

    Every figure here is already public to the room (poll.update carries each poll's vote
    total; questions and message reactions are rendered in chat/Q&A), so putting them on a
    tick that reaches every socket exposes nothing new."""
    return {
        "questions_asked": counts["questions"],
        "reactions": counts["reactions"],
        "poll_votes": counts["poll_votes"],
        "poll_participation": round(100 * counts["poll_votes"] / peak, 1) if peak else None,
    }


async def analytics_now(ctx) -> dict:
    """The live analytics block: real counters, real presence, honest nulls."""
    people = await bus.presence_all(ctx.event_id)
    state = await bus.state_get(ctx.event_id)
    split = _split(people)
    now = datetime.now(timezone.utc)

    def work(db):
        counts = _counts(db, ctx.event_id, ctx.org_id)
        recent = _counts(db, ctx.event_id, ctx.org_id, since=now - timedelta(minutes=1))
        session = _current_session(db, ctx)
        history = db.scalars(
            select(AnalyticsSnapshot)
            .where(AnalyticsSnapshot.event_id == ctx.event_id)
            .order_by(AnalyticsSnapshot.created_at.desc()).limit(RETENTION_POINTS)
        ).all()
        return counts, recent, (session.peak_viewers if session else 0), list(reversed(history))

    counts, recent, peak, history = await mod.tx(work)
    peak = max(peak, split["viewers"], int(state.get("peak_viewers") or 0))
    from .watch_time import calculate_viewer_watch_time
    wt = calculate_viewer_watch_time(people, now_ts=now.timestamp())
    return {
        "analytics": {
            **split,
            "peak_viewers": peak,
            "avg_watch_seconds": wt.get("average_watch_seconds"),
            "average_watch_seconds": wt.get("average_watch_seconds"),
            "total_watch_seconds": wt.get("total_watch_seconds"),
            "watch_hours": wt.get("watch_hours"),
            "chat_per_minute": recent["messages"],
            **_interaction_totals(counts, peak),
            "engagement": engagement_score(counts, peak),
            "devices": _distribution(people, "device"),
            "platforms": _distribution(people, "platform"),
            "browsers": _distribution(people, "browser"),
            # No GeoIP in this stack; a fabricated map is worse than an absent one.
            "countries": None,
            "countries_note": "Country breakdown needs a GeoIP lookup (not integrated).",
            "retention": [
                {"t": mod._iso(h.created_at), "viewers": h.viewers,
                 "participants": h.participants, "on_stage": h.on_stage}
                for h in history
            ],
        }
    }


def media_notify_started(db, session) -> None:
    """ZST-EC-001 MED-004. INTERNAL operator notice only.

    Imports media_comms lazily and swallows every failure: a notification must never
    be able to stop a broadcast going live. It reaches no audience-facing sender —
    internal media state is not audience communication consent.
    """
    try:
        from . import media_comms

        media_comms.notify_session_started(db, media_comms._Bg(), session)
    except Exception:  # noqa: BLE001
        log.exception('MED-004 start notice failed')


def media_notify_ended(db, session) -> None:
    """ZST-EC-001 MED-004 end. Same posture as media_notify_started."""
    try:
        from . import media_comms

        media_comms.notify_session_ended(db, media_comms._Bg(), session)
    except Exception:  # noqa: BLE001
        log.exception('MED-004 end notice failed')


def _record_media_health(ctx, health: dict) -> dict:
    """Persist the governed health level for MED-005 and return it unchanged.

    Returns its input so the console payload is untouched — this is observation, not a
    second opinion. Repeated evaluations at the same level record and send nothing; only a
    transition is a communication event, which is what stops a polling loop from mailing an
    operator every tick.
    """
    try:
        from . import media_comms

        db = mod.SessionLocal()
        try:
            session = _current_session(db, ctx)
            if session is not None:
                media_comms.record_health(db, media_comms._Bg(), session, health)
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - health reporting must not break the console payload
        log.exception("MED-005 health transition recording failed")
    return health


# The health level used when the signals health is derived FROM could not be read at all.
# Distinct from "down" on purpose, and the distinction is the whole point: "down" is a claim
# about the broadcast ("nothing is being published"), while this is a claim about our own
# telemetry ("we cannot see"). Redis holding presence and the producer's publication report
# means a Redis outage blinds both — and answering "the media stopped" because the store we
# keep the evidence in is unreachable is a fabrication, not a conservative default. The
# client renders it through HEALTH_LABEL in data/host.js as "Media state unknown".
HEALTH_UNKNOWN = "unknown"
MEDIA_STATE_UNKNOWN = "Live media state unavailable"


def health_of(split: dict, status: str, recording_enforced: bool | None,
              producer_publishing: bool | None = None,
              evidence_available: bool = True) -> dict:
    """Live health from signals we actually have: is it live, is anybody publishing, how
    many connections report poor quality, did the recording attach.

    `evidence_available=False` means one of the two media signals below could not be READ at
    all — not that it reported nothing. It is deliberately one flag for "we are blind"
    rather than a per-signal flag, because every caller that loses one of them loses the
    ability to conclude "down", and the caller is the right place to decide that (each one
    computes it explicitly rather than passing a condition through). It reports
    HEALTH_UNKNOWN rather than reading an unread presence set as an empty room.

    `producer_publishing` is the PRODUCER's own verified report (see media_publishing_get /
    the broadcast.media_state action): the host's client checked
    room.localParticipant's real track publications and told us whether LiveKit is actually
    holding one. It is OR'd with presence's webhook-driven `publishing` count rather than
    replacing it, because the two have different blind spots and neither alone is reliable:

      * presence `publishing` is written ONLY by the LiveKit track_published/track_unpublished
        webhook (routers/live.py). If the LiveKit project has no webhook pointing at this
        deployment — nothing in this repo configures one, and SETUP_GUIDE.md never mentioned
        the endpoint — that count is permanently 0, so EVERY live event looked like "No media
        is being published" and the sampler degraded it ~20s after go-live.
      * the producer's report can't see a publication that the SFU dropped without telling
        the client.

    Media is treated as flowing when EITHER says so, and as down only when NEITHER does.
    """
    # Before anything is derived from `split`: with no presence read there is no evidence
    # either way, and every branch below would otherwise read "absent" as "zero".
    if not evidence_available:
        return {"level": HEALTH_UNKNOWN, "issues": [MEDIA_STATE_UNKNOWN],
                "evidence_available": False}

    media_live = bool(split["publishing"]) or bool(producer_publishing)
    issues = []
    if status == "live" and not media_live:
        issues.append("No media is being published")
    if status == "paused":
        issues.append("Broadcast is paused")
    if split["participants"] and split["poor_connections"] / max(split["participants"], 1) > 0.25:
        issues.append(f"{split['poor_connections']} participants on a poor connection")
    if recording_enforced is False:
        issues.append("Recording is not being captured")
    level = "down" if status == "live" and not media_live else "warn" if issues else "ok"
    return {"level": level, "issues": issues, "evidence_available": True}


# ── snapshot contribution ─────────────────────────────────────────────────────

async def snapshot_extra(ctx) -> dict:
    """Merged into the socket's opening snapshot (registered below), so the host console
    paints a complete control room from the first frame."""
    state = await ensure_state(ctx)

    def work(db):
        session = _current_session(db, ctx)
        # Singular summary field stays pointed at the primary (or the only row) — the full
        # pair, when dual recording is running, is in `recordings` below.
        actives = _current_recordings(db, ctx)
        active = actives[0] if actives else None
        recent = db.scalars(
            select(LiveRecording)
            .where(LiveRecording.event_id == ctx.event_id, LiveRecording.org_id == ctx.org_id)
            .order_by(LiveRecording.created_at.desc()).limit(20)
        ).all()
        return (session_out(session, state.get("settings")),
                recording_out(active) if active else None,
                [recording_out(r) for r in recent])

    session, recording, recordings = await mod.tx(work)
    extra = await analytics_now(ctx)
    # The analytics block already carries the presence split, so health is derived from it
    # rather than fetching every participant a second time on the connect path.
    split = extra["analytics"]
    if ctx.can_moderate:
        # Staff consoles only: reading the whole session ledger on every VIEWER connect
        # would make a crowd's joins quadratic. Viewers' consoles do not show it; the
        # sampler's tick keeps the console's copy current from here.
        try:
            split["sessions"] = await sessions_now(ctx.event_id, session.get("started_at"))
        except bus.transient_errors():
            pass
    return {
        **extra,
        "broadcast": session,
        "recording": recording,
        "recordings": recordings,
        "can_host": ctx.can_host,
        "countdown_until": state.get("countdown_until"),
        # ZST-EC-001 MED-005. health_of() stays the ONE authoritative calculation; the
        # transition is recorded from its output so a level CHANGE can be announced without
        # this module or media_comms re-deriving health.
        "health": _record_media_health(
            ctx, health_of(split, session["status"],
                           recording["enforced"] if recording else None,
                           await media_publishing_get(ctx.event_id))),
        "livekit_url": livekit.settings.LIVEKIT_URL or None,
        # Present only for hosts, and only when LiveKit is configured. This is the token
        # hooks/useLiveKitPublish.js connects and publishes with once `live` is true — see
        # that hook and _preview's own publish_token above for the same token (and the same
        # secondary(..., "host") tagging — see services/livekit.py) on the pre-go-live path.
        "publish_token": livekit.create_stream_token(livekit.secondary(ctx.identity, "host"), ctx.room, True)
        if (ctx.can_host and livekit.configured()) else None,
    }


# ── analytics sampler ─────────────────────────────────────────────────────────

# ── orphan / stale-session reconciliation (analytics_snapshots FK) ────────────
# PRODUCTION BUG (Cloud Run): the sampler failed a whole tick with
#   IntegrityError (ForeignKeyViolation): insert on "analytics_snapshots"
#   violates "analytics_snapshots_event_id_fkey"
#
# `event_id` reaches AnalyticsSnapshot from exactly ONE place: the BroadcastSession rows
# with ended_at IS NULL, below. It was read in one short-lived transaction (mod.tx) and the
# snapshot written in a LATER, separate one, with no existence check in between — so a hard
# delete of the events row landing in that window made the insert fail.
#
# Every FK referencing events.id is ON DELETE NO ACTION (verified against the production
# schema), so an events row cannot be deleted while ANY dependent row — including the
# BroadcastSession the sampler is holding — still references it. A genuinely missing event
# therefore implies its session row was deleted first, in the same operation, moments
# earlier. That is a reachable sequence (a maintenance/teardown job clearing an event's
# dependents and then the event itself).
#
# Two DIFFERENT problems are fixed here, and they need different treatment:
#
#   1. THE RACE (rare, unavoidable): the events row disappears between the read and the
#      insert. Existence is re-checked inside the SAME transaction as the insert, and the
#      residual window is closed by catching ONLY a ForeignKeyViolation naming this
#      constraint. Every other IntegrityError propagates.
#
#   2. THE LEAK (the routine case, and why ticks were generated forever): sessions whose
#      Event is soft-deleted or has reached a terminal status still have ended_at IS NULL,
#      so they were sampled every SAMPLE_SECONDS indefinitely. Measured on production:
#      11 open sessions, oldest 29 days, 6 of them belonging to soft-deleted events, against
#      ~548k analytics_snapshots rows. They leaked because _end never ran for them (host
#      closed the tab, instance restarted, or the event ended through another route) and
#      because bus.presence_clear is only ever called from the LiveKit room_finished
#      webhook, which this deployment does not have configured. They are now retired once
#      rather than skipped forever.
#
# Deliberately NOT done: dropping the FK, creating placeholder Event rows, or catching
# generic Exception. The FK is the invariant that surfaced this, and it stays.
_TERMINAL_EVENT_STATUSES = ("ended", "cancelled", "archived")

# A session left open against a terminal/soft-deleted event is closed with this reason, so
# the record distinguishes it from a host-ended or emergency-stopped broadcast
# (BroadcastSession.ended_reason: host | emergency_stop | room_finished).
STALE_SESSION_REASON = "stale_event"

FK_VIOLATION_PGCODE = "23503"


def _is_missing_event_fk(exc: IntegrityError) -> bool:
    """True ONLY for "this snapshot's event_id has no events row".

    Deliberately narrow. A unique-constraint regression, a different FK, or any other
    IntegrityError is a real defect and must reach run_sampler's error log with its
    traceback — so this matches on the SQLSTATE plus the constraint name psycopg2 reports in
    `diag`, never on free-form message text (which is locale- and version-dependent).
    """
    orig = getattr(exc, "orig", None)
    if getattr(orig, "pgcode", None) != FK_VIOLATION_PGCODE:
        return False
    diag = getattr(orig, "diag", None)
    constraint = getattr(diag, "constraint_name", None) or ""
    if constraint:
        return constraint == "analytics_snapshots_event_id_fkey"
    # Some psycopg2 builds leave diag.constraint_name empty. Already gated behind SQLSTATE
    # 23503 above, so this fallback only has to identify WHICH foreign key.
    table = getattr(diag, "table_name", None) or ""
    return table == "analytics_snapshots" or "analytics_snapshots" in str(orig)


# Returned by the snapshot writer when the event vanished under it — distinguishable from a
# real counts dict, and from None.
_EVENT_GONE = object()


async def _retire_stale_session(session_id: str, event_id: str, reason: str) -> bool:
    """Stop an un-endable session being a tick source forever, and drop the transient
    runtime state that outlived it.

    Closes the BroadcastSession (if it still exists — when the event was hard-deleted the
    session row is already gone, since every FK to events is NO ACTION) and clears the
    event's bus presence/state/bans/reactions, which nothing else clears on this deployment.

    Does NOT call media_notify_ended: that emails operators that a broadcast ended, and this
    is bookkeeping on a session which stopped existing in any meaningful sense days ago.
    Does NOT touch Event.status either — reconciling a leaked session must never resurrect
    or re-end an event's own lifecycle.
    """
    now = datetime.now(timezone.utc)

    def started(db):
        row = db.get(BroadcastSession, uuid.UUID(session_id))
        return row.started_at if row is not None else None

    try:
        final_summary = await bus.session_finalize(
            event_id, end_time=now.timestamp(), broadcast_start_ts=await mod.tx(started))
    except Exception:
        final_summary = None

    def work(db):
        row = db.get(BroadcastSession, uuid.UUID(session_id))
        if row is None or row.ended_at is not None:
            return False
        row.status = "ended"
        row.ended_at = now
        row.ended_reason = STALE_SESSION_REASON
        row.paused_at = None
        if final_summary and final_summary.get("measured"):
            row.settings = {**(row.settings or {}), "analytics_summary": final_summary}
        # Any recording still open on this session goes with it. Retiring the session and
        # leaving its LiveRecording at "recording" is what produced the reported state: an
        # event reading Ended while its Recording tab said "This recording is still running.
        # It will finish when the broadcast ends" — of a broadcast that ended days earlier.
        # Nothing else would ever have closed those rows; _stop_recording_rows only runs on
        # the host's own stop/end path, which by definition did not happen here.
        #
        # "processing", not "stopped" or "failed": this says the capture is no longer
        # running, which is all that is actually known. Whether a file landed is LiveKit's
        # to answer, and _reconcile_recordings_once asks it.
        for rec in db.scalars(
            select(LiveRecording).where(
                LiveRecording.session_id == row.id,
                LiveRecording.status.in_(("recording", "paused")),
            )
        ).all():
            rec.status = "processing" if rec.egress_id else "failed"
            rec.stopped_at = rec.stopped_at or now
            rec.paused_at = None
            if not rec.egress_id and not rec.error:
                rec.error = "The broadcast session was closed without a recording job running."
            log.warning("stale_session_recording session_id=%s recording_id=%s -> %s",
                        session_id, rec.id, rec.status)
        return True

    closed = await mod.tx(work)
    # Structured, WARNING, and emitted once per session rather than once per tick — the
    # session leaves the query above the moment it is closed. No traceback: this is a known
    # stale-state condition, not a failure needing a stack.
    log.warning("analytics_sampler_orphan_event event_id=%s session_id=%s action=%s reason=%s",
                event_id, session_id, "skip_snapshot", reason)
    try:
        await bus.presence_clear(event_id)
    except Exception:  # noqa: BLE001 — a bus hiccup must not undo the DB reconciliation above
        log.exception("analytics_sampler_orphan_event event_id=%s: bus state not cleared", event_id)
    return closed


async def _sample_once() -> list[tuple[str, dict]]:
    """One pass over every non-ended session. Runs on its own ticker (see main.lifespan) —
    separate from the moderation scheduler so neither has to import the other.

    PostgreSQL is the only authority for whether an Event exists: the join below and the
    re-check inside the snapshot transaction both read the events table. Nothing here trusts
    process memory or the bus for existence — those hold presence and settings, and both
    outlive a deleted event (see _retire_stale_session).
    """
    def _open_sessions(db):
        # LEFT JOIN, not a filter: a session whose event is missing must be VISIBLE here so
        # it can be retired, rather than silently excluded and left to leak.
        rows = db.execute(
            select(BroadcastSession, Event.id, Event.status, Event.deleted_at)
            .outerjoin(Event, Event.id == BroadcastSession.event_id)
            .where(BroadcastSession.ended_at.is_(None))
        ).all()
        return [
            {"event_id": str(sess.event_id), "org_id": str(sess.org_id), "id": str(sess.id),
             "status": sess.status, "peak": sess.peak_viewers, "started_at": sess.started_at,
             "event_exists": ev_id is not None,
             "event_status": ev_status,
             "event_deleted": ev_deleted is not None}
            for sess, ev_id, ev_status, ev_deleted in rows
        ]

    sessions = await mod.tx(_open_sessions)

    out = []
    for s in sessions:
        event_id = s["event_id"]

        # ── stale-session reconciliation, BEFORE any write ────────────────────
        # Ahead of the snapshot so the routine cases never reach the insert at all. Each of
        # these retires the session once, after which it drops out of the query above.
        if not s["event_exists"]:
            await _retire_stale_session(s["id"], event_id, "event_row_missing")
            continue
        if s["event_deleted"]:
            await _retire_stale_session(s["id"], event_id, "event_soft_deleted")
            continue
        if s["event_status"] in _TERMINAL_EVENT_STATUSES:
            await _retire_stale_session(s["id"], event_id, "event_status_" + str(s["event_status"]))
            continue

        # Presence is Redis-backed in production, and a connectivity fault reading it is not
        # a fact about this broadcast — it is the absence of one. Caught per session, and
        # narrowly (bus.transient_errors() is the connection/timeout family only, so a JSON
        # or type error in a presence record still propagates as the defect it is).
        #
        # THE PRODUCTION FAILURE: this call raised `TimeoutError: Timeout connecting to
        # server` straight past the loop into run_sampler's handler, so ONE unreachable read
        # cost every remaining open session its tick — not just this one.
        try:
            people = await bus.presence_all(event_id)
        except bus.transient_errors() as exc:
            log.warning(
                "analytics_sampler_presence_unavailable event_id=%s session_id=%s "
                "redis_status=%s error=%s action=%s",
                event_id, s["id"], bus.status_of(exc), type(exc).__name__,
                "skip_snapshot_and_health")
            # Deliberately NOT written: a snapshot row (a fabricated 0 is indistinguishable
            # from a genuinely empty room in the retention graph forever), the peak, and —
            # above all — a health verdict. See the mark_degraded branch below: an empty
            # presence set with status=="live" scores "down" and would durably flip
            # Event.status to "degraded" in Postgres for every live event on the platform,
            # on no evidence beyond Redis being unreachable.
            out.append((event_id, {
                # No counter fields at all. useLiveEvent.js merges a tick into the previous
                # analytics block, so omitting them leaves the console's last real numbers
                # standing instead of overwriting them with invented zeros.
                "presence_available": False,
                "health": health_of(_split([]), s["status"], None, evidence_available=False),
                "t": datetime.now(timezone.utc).isoformat(),
            }))
            continue

        # Nobody connected and never started: nothing worth a row.
        if not people and s["status"] == "preview":
            continue
        split = _split(people)
        peak = max(s["peak"], split["viewers"])

        def write(db, s=s, split=split, peak=peak):
            # Existence re-checked in the SAME transaction that inserts the snapshot, which
            # is what makes the check meaningful — the join above ran in a different,
            # already-committed transaction.
            if db.get(Event, uuid.UUID(s["event_id"])) is None:
                return _EVENT_GONE
            counts = _counts(db, uuid.UUID(s["event_id"]), uuid.UUID(s["org_id"]))
            db.add(AnalyticsSnapshot(
                event_id=uuid.UUID(s["event_id"]), org_id=uuid.UUID(s["org_id"]),
                viewers=split["viewers"], participants=split["participants"],
                on_stage=split["speakers"] + split["hosts"], messages=counts["messages"],
                questions=counts["questions"], reactions=counts["reactions"], hands=split["hands"],
            ))
            if peak > s["peak"]:
                session = db.get(BroadcastSession, uuid.UUID(s["id"]))
                if session:
                    session.peak_viewers = peak
            return counts

        # The residual race: the events row can still be deleted between write()'s own
        # db.get and the COMMIT. mod.tx already rolls that transaction back and closes its
        # session (moderation._run), so only THIS session's tick is affected — every
        # remaining session is still sampled by the rest of this loop.
        try:
            counts = await mod.tx(write)
        except IntegrityError as exc:
            if not _is_missing_event_fk(exc):
                raise
            await _retire_stale_session(s["id"], event_id, "event_deleted_during_insert")
            continue
        if counts is _EVENT_GONE:
            await _retire_stale_session(s["id"], event_id, "event_deleted_before_insert")
            continue

        await bus.state_set(event_id, {"peak_viewers": peak})

        # The producer's own publication report lives in the same Redis-backed state, so it
        # shares presence's failure mode. Losing it is not evidence of a dropped stream
        # either, so the health verdict below is only trustworthy when we still hold at
        # least one positive signal. Computed here, explicitly, rather than passed through
        # as a condition: presence's webhook-driven `publishing` count is real evidence on
        # its own, so an unreadable producer report only blinds us when that count is 0.
        try:
            producer_publishing = await media_publishing_get(event_id)
            media_evidence = True
        except bus.transient_errors() as exc:
            log.warning("analytics_sampler_media_state_unavailable event_id=%s session_id=%s "
                        "redis_status=%s error=%s", event_id, s["id"], bus.status_of(exc),
                        type(exc).__name__)
            producer_publishing = None
            media_evidence = bool(split["publishing"])

        health = health_of(split, s["status"], None, producer_publishing,
                           evidence_available=media_evidence)

        # This IS the audit's "reconciliation" mechanism, not a separate ticker: every open
        # session gets its real, LiveKit-webhook-driven publishing state cross-checked
        # against the DB every SAMPLE_SECONDS, and self-corrects in either direction. A
        # startup grace window keeps the normal post-Go-Live camera/mic warm-up from being
        # mistaken for a drop; health_of() itself already never reports "down" for a paused
        # session, so a manual pause can never trigger this.
        if health["level"] == HEALTH_UNKNOWN:
            # No verdict in EITHER direction. mark_recovered is as much a claim as
            # mark_degraded — reaching it here would flip a genuinely degraded event back to
            # "live" in Postgres for the same bad reason, just with the sign reversed.
            pass
        elif health["level"] == "down":
            started = s["started_at"]
            past_grace = started is None or (
                datetime.now(timezone.utc) - started).total_seconds() > DEGRADE_GRACE_SECONDS
            if past_grace:
                await mark_degraded(event_id, s["org_id"], "No media is being published")
        else:
            await mark_recovered(event_id, s["org_id"])

        tick = {
            **split, "peak_viewers": peak,
            **_interaction_totals(counts, peak),
            "engagement": engagement_score(counts, peak),
            "avg_watch_seconds": _watch_seconds(people, datetime.now(timezone.utc).timestamp()),
            "health": health,
            "t": datetime.now(timezone.utc).isoformat(),
        }
        # Session-aware metrics (services/viewing_sessions.py), computed once per event per
        # tick here rather than on every socket connect. Left out entirely if the ledger is
        # unreadable, for the same reason the counters are above: the console keeps its last
        # real numbers rather than receiving invented ones.
        try:
            tick["sessions"] = await sessions_now(event_id, s["started_at"])
        except bus.transient_errors():
            pass
        out.append((event_id, tick))
    return out


async def sessions_now(event_id, started_at) -> dict:
    """The live session summary for one broadcast, straight from the ledger."""
    from .viewing_sessions import summarize_sessions
    rows = await bus.session_get_all(event_id)
    return summarize_sessions(rows, broadcast_start_ts=started_at,
                              now_ts=datetime.now(timezone.utc).timestamp())


# How long a recording may sit un-finalised before the sampler asks LiveKit about it
# directly. Comfortably longer than a normal upload, so the webhook always wins the race and
# reconciliation stays the exception it is meant to be.
RECORDING_FINALISE_GRACE = timedelta(minutes=10)
RECONCILE_BATCH = 20


async def _reconcile_recordings_once() -> int:
    """Catch up the rows a missed `egress_ended` webhook would otherwise strand forever.

    reconcile_stuck_recording() has existed since the live-operations work and was correct,
    complete, and CALLED BY NOTHING — referenced only from a comment. So the entire
    missed-webhook recovery story was theoretical: if LiveKit could not reach
    /api/live/webhooks/livekit (wrong URL, restart mid-flight, a 500 on our side), the row
    stayed "recording" indefinitely, the library never listed it, and the event's Recording
    tab claimed the broadcast was still running.

    Deliberately NOT a new ticker. This rides the analytics sampler that is already running
    on its own interval, so there is one background loop, not two, and no new polling
    mechanism to reason about. The grace window and the batch cap keep it cheap: on a healthy
    deployment this query returns nothing and costs one indexed scan per tick.

    Idempotent by construction — it finalises through record_egress_result, the same writer
    the webhook uses, so a row reconciled here is indistinguishable from one finalised
    normally, and a webhook arriving late simply writes the same values again.
    """
    cutoff = datetime.now(timezone.utc) - RECORDING_FINALISE_GRACE

    def _stuck(db):
        return [
            (str(r.id), r.egress_id)
            for r in db.scalars(
                select(LiveRecording)
                .where(
                    LiveRecording.egress_id.isnot(None),
                    LiveRecording.status.in_(("recording", "paused", "processing")),
                    LiveRecording.created_at < cutoff,
                )
                .order_by(LiveRecording.created_at)
                .limit(RECONCILE_BATCH)
            ).all()
        ]

    rows = await mod.tx(_stuck)
    finalised = 0
    for recording_id, egress_id in rows:
        try:
            if await reconcile_stuck_recording(recording_id, egress_id) == "finalized":
                finalised += 1
        except Exception:  # noqa: BLE001 — one bad row must not stop the rest
            log.exception("recording reconciliation failed for %s", recording_id)
    return finalised


async def run_sampler(interval: float = SAMPLE_SECONDS) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await _reconcile_recordings_once()
            for event_id, tick in await _sample_once():
                # Per event: publishing goes through the same Redis, so during an outage
                # every one of these fails. One unreachable publish must not discard the
                # ticks already computed for the other events in this pass.
                try:
                    await bus.publish(event_id, "analytics", "analytics.tick", tick)
                except bus.transient_errors() as exc:
                    log.warning("analytics_sampler_tick_undelivered event_id=%s "
                                "redis_status=%s error=%s", event_id, bus.status_of(exc),
                                type(exc).__name__)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a bad sample must not kill the sampler
            log.exception("analytics sampler tick failed")


# ── registration into the shared dispatcher ───────────────────────────────────

ACTIONS = {
    "broadcast.golive": _golive,
    "broadcast.pause": _pause,
    "broadcast.resume": _resume,
    "broadcast.end": _end,
    "broadcast.emergency_stop": lambda c, p: _end(c, p, emergency=True),
    "broadcast.preview": _preview,
    "broadcast.media_state": _media_state,
    "broadcast.countdown": _countdown,
    "broadcast.settings": _settings,
    "recording.start": _recording_start,
    "recording.pause": _recording_pause,
    "recording.resume": lambda c, p: _recording_pause(c, p, resume=True),
    "recording.stop": _recording_stop,
    "stage.camera": lambda c, p: _stage_media(c, p, "camera"),
    "stage.share": lambda c, p: _stage_media(c, p, "share"),
    "stage.admit": _stage_admit,
    "stage.admit_all": _stage_admit_all,
    "stage.mute_all": _stage_mute_all,
}

# Broadcast + recording control is host-only. Stage controls deliberately stay on the
# default can_moderate gate instead (whoever runs the audience already has participant.*
# powers, and muting the room is audience management) — which is also what keeps a legacy
# moderator assignment able to do its job without reaching the controls that end a stream.
HOST_ONLY = {a for a in ACTIONS if a.startswith(("broadcast.", "recording."))}

mod.ACTIONS.update(ACTIONS)
mod.HOST_ONLY.update(HOST_ONLY)
mod.SNAPSHOT_EXTRAS.append(snapshot_extra)
