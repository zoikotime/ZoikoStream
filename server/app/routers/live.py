"""Live event realtime surface.

  WS   /live/events/{event_id}/ws?token=<jwt>   console + viewer socket (both directions)
  POST /live/webhooks/livekit                   LiveKit room events -> presence + bus

That is the whole API addition. Everything the console does travels over the socket:
adding ~30 REST endpoints beside it would double the auth, permission and audit surface
for no gain, and every mutation has to be broadcast anyway. The initial snapshot arrives
as the first frame, so there is no separate "load the page" request either — which is
what makes "never refresh" true rather than aspirational.

Which event to moderate is resolved by the client with the EXISTING /events API
(`GET /events?status=live`); no new lookup endpoint.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from ..config import settings
from ..crud import event as event_crud
from ..db import SessionLocal, get_db
from ..models import EventRegistration, Organization, User
from ..ratelimit import SlidingWindow
from ..security import ALGORITHM, decode_registration_token
from ..services import bus, livekit, org_state
from ..services import audience as audience_svc
from ..services import moderation as mod
# Importing these registers the host/producer actions and the contributor-backstage
# actions into mod.ACTIONS, the host-only permission set, and their snapshot
# contributions. Import is one-way (broadcast/contributor -> moderation), which is why it
# happens here and not in moderation.
from ..services import broadcast  # noqa: F401
from ..services import contributor  # noqa: F401

log = logging.getLogger(__name__)

# Delayed presence re-checks (see _drop_if_abandoned); held so they are not garbage-collected.
_rechecks: set[asyncio.Task] = set()


async def _drop_if_abandoned(event_id, identity: str) -> None:
    """When a socket closes while its identity still lists other connections, those may
    belong to a worker that died without running its close handler. Look again once they
    would have gone stale: if nothing live is left, remove the presence then, rather than
    leaving the person counted for the rest of the event."""
    await asyncio.sleep(bus.CONN_STALE_SECONDS + 1)
    try:
        if await bus.connection_count(event_id, identity) == 0:
            gone = await bus.presence_remove(event_id, identity)
            if gone:
                await bus.publish(event_id, "participants", "participant.leave", gone)
    except Exception:  # noqa: BLE001 - a missed re-check must not raise into the loop
        log.exception("presence re-check failed for event %s", event_id)
router = APIRouter(prefix="/live", tags=["live"])

# Rate limit per CONNECTION (not per user): an operator with two tabs gets two budgets,
# which is correct — the limit exists to stop one socket flooding the bus. The window
# itself is ratelimit.SlidingWindow, shared with the HTTP limiter so there is one
# implementation of the algorithm.
RATE_LIMIT = 30           # actions ...
RATE_WINDOW = 10.0        # ... per this many seconds
IDLE_TIMEOUT = 90.0       # no frame at all for this long -> reap the socket (client pings every 15s)

# A signed-in connection's sign-in session is re-checked on this beat while the socket stays
# open (services/auth_sessions.py), so the socket ends with the session — idle or maximum
# length reached, signed out, user deactivated, organization restricted — instead of staying
# privileged until some later HTTP request notices. Re-checking never extends anything, and
# the socket's own heartbeats are not activity.
SESSION_RECHECK_SECONDS = 60.0
# A re-check that cannot reach the database is retried on the next beat; after this many in a
# row the socket closes with a RETRYABLE code, so the client reconnects and is checked afresh
# rather than keeping an unverifiable privileged connection open indefinitely.
SESSION_RECHECK_FAILURE_LIMIT = 3
# App-defined close code: "the sign-in this socket was opened with has ended". The client
# (useEventStream) signs the user out exactly as for a 401, using the reason the close carries.
SESSION_ENDED_CLOSE_CODE = 4401


class _SessionEnded:
    """Queued for THIS connection's writer by its session guard. A plain object, never JSON,
    so nothing arriving over the bus can impersonate it."""

    def __init__(self, code: int, reason: str):
        self.code = code
        self.reason = reason

# Reactions get their OWN budget rather than drawing on the shared one above, for two
# reasons that both matter at once:
#   * a viewer hammering the reaction bar must not be able to spend the budget their own
#     chat/Q&A/poll actions need — before this, ~30 quick taps locked a viewer out of
#     chatting for the rest of the window;
#   * and the reverse: a chatty viewer must not lose the ability to react.
# 12 per 3s is far above deliberate tapping (a human tops out around 5/s for a moment) and
# far below a scripted flood, which is the abuse this exists to bound. Server-side and per
# CONNECTION, so it holds regardless of what the browser does and regardless of which Cloud
# Run instance the socket landed on.
REACTION_LIMIT = 12
REACTION_WINDOW = 3.0

# Actions whose over-budget frames are dropped in SILENCE instead of answered with a
# moderator/error frame. Only ephemeral, fire-and-forget visuals belong here: a reaction the
# server declines to fan out leaves nothing for the viewer to do about it, and a toast per
# dropped tap during a flood is itself the flood. Every other refusal is still reported —
# a viewer whose chat message is rejected has to be told.
SILENT_OVER_BUDGET = frozenset({"reaction.add"})


# Taking a broadcast off air must never be refused because of what else this console sent: with
# one shared budget, a burst of Go Live retries locked the host out of End Event and Emergency
# stop. Bounded all the same, far above anything a person clicking a two-step control can reach.
STOP_ACTIONS = frozenset({"broadcast.end", "broadcast.emergency_stop"})
STOP_LIMIT = 10
STOP_WINDOW = 10.0


def budget_for(action: str, general: SlidingWindow, reactions: SlidingWindow,
               stops: SlidingWindow | None = None) -> SlidingWindow:
    """Which of a connection's budgets an action spends from.

    A function rather than an inline conditional so the POLICY is assertable on its own
    (test_viewer_reactions.py) — "a reaction flood must not exhaust the budget this socket's
    chat needs" is a claim about behaviour, and it should be possible to prove it without
    standing up a socket and timing 30 frames.
    """
    if action == "reaction.add":
        return reactions
    return stops if stops is not None and action in STOP_ACTIONS else general


def _user_from_token(token: str | None, db: Session) -> User | None:
    """Same verification as security.get_current_user, but reading the token from the
    query string: the browser WebSocket API cannot set an Authorization header."""
    if not token:
        return None
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
        user = db.get(User, payload["sub"])
    except (JWTError, KeyError):
        return None
    if not (user and user.is_active):
        return None
    # The token's server-side session must still be live (services/auth_sessions.py), exactly
    # as for HTTP. Checked at connect only, and never extended here: a socket's heartbeats are
    # not user activity, so an abandoned console cannot keep its session alive.
    from ..services import auth_sessions
    try:
        auth_sessions.check(db, payload.get("sid"), user)
    except auth_sessions.SessionInvalid:
        return None
    return user


def _token_claims(token: str | None) -> dict | None:
    """The claims of a token THIS server signed, or None (missing, forged, expired)."""
    if not token:
        return None
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return None


def _session_verdict(user_id, sid: str | None, path: str) -> tuple[int, str] | None:
    """None while a signed-in socket may stay open; otherwise (close code, reason).

    The same rules as every authenticated HTTP request (security.get_current_user) plus the
    organization gate the socket applied at connect. Its own short-lived DB session: called
    from a thread, on a beat, for as long as the socket lives.
    """
    from ..services import auth_sessions

    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if user is None or not user.is_active:
            return SESSION_ENDED_CLOSE_CODE, "reauth"
        try:
            auth_sessions.check(db, sid, user)
        except auth_sessions.SessionInvalid as exc:
            # The same vocabulary the client already maps from a structured 401
            # (sessionStore.sessionEndReasonOf): a revocation is "revoked", an expiry its reason.
            return SESSION_ENDED_CLOSE_CODE, ("revoked" if exc.code == auth_sessions.SESSION_REVOKED
                                              else exc.reason)
        org = db.get(Organization, user.org_id) if user.org_id else None
        blocked = org_state.blocked_reason(org, path)
        if blocked is not None:
            # Not a session end: the same deliberate, non-retryable refusal as at connect.
            label = org_state.STATE_LABELS.get(blocked, blocked)
            return status.WS_1008_POLICY_VIOLATION, f"This organization is {label}"
        return None
    finally:
        db.close()


def _registration_from_reg_token(reg: str | None, event_id: uuid.UUID, db: Session) -> EventRegistration | None:
    """The anonymous-viewer counterpart to _user_from_token: a self-serve name+email
    registration (routers/events.py register_for_event) stands in for a login. Same token
    the /watch HTTP endpoint already accepts as `?reg=`, reused here so one registration
    covers both video access and chat/Q&A/polls."""
    if not reg:
        return None
    email = decode_registration_token(reg, event_id)
    if not email:
        return None
    return event_crud.get_registration(db, event_id, email)


async def _accept(websocket: WebSocket, event_id: uuid.UUID) -> bool:
    """accept(), swallowing the one specific race that isn't a bug: resolve_ctx/ensure_state
    await a thread/Redis round-trip, and a client that navigates away or closes the tab
    mid-flight leaves the transport already torn down by the time we get here — uvicorn then
    rejects the belated accept with a RuntimeError ("Expected 'websocket.send' or
    'websocket.close', but got 'websocket.accept'"). Returns False so the caller bails out
    without touching the (already-dead) socket again; any OTHER RuntimeError — a real bug —
    still propagates."""
    try:
        await websocket.accept()
        return True
    except RuntimeError as exc:
        if "websocket.accept" not in str(exc):
            raise
        log.debug("live socket for event %s: client gone before accept completed: %s", event_id, exc)
        return False


async def _connect_failed(websocket: WebSocket, event_id: uuid.UUID, ctx, stage: str,
                          accepted: bool = False) -> None:
    """Close a socket that could not be set up, deliberately and audibly.

    The client tells "do not retry" from "retry later" purely by close code
    (useEventStream.js FATAL_CODES). An exception escaping the connect path produced neither:
    the socket died abnormally, the browser retried on a backoff forever, and the only trace
    of WHY was an unhandled-error line with no event context. 1011 stays RETRYABLE on purpose
    - a Redis blip or a slow database should be retried - but the client is now told that is
    what happened, and the log names the stage and the event.

    Logs identifiers only: event, org, user, failing stage. Never the token."""
    log.exception("live socket connect failed at %s for event %s (org %s, user %s)",
                  stage, event_id, getattr(ctx, "org_id", None), getattr(ctx, "user_id", None))
    try:
        if accepted or await _accept(websocket, event_id):
            await websocket.close(code=status.WS_1011_INTERNAL_ERROR,
                                  reason="Live service is temporarily unavailable")
    except (RuntimeError, WebSocketDisconnect):
        pass   # already gone; the log above is the record that matters


@router.websocket("/events/{event_id}/ws")
async def live_socket(websocket: WebSocket, event_id: uuid.UUID, token: str | None = None, reg: str | None = None, link: str | None = None):
    # Real device/platform mix for the host's analytics panel, straight off the handshake.
    # Nothing is inferred beyond what the UA states; unknowns stay "Unknown".
    agent = broadcast.classify_ua(websocket.headers.get("user-agent"))
    db = next(get_db())
    try:
        user = _user_from_token(token, db)
        # Anonymous credentials are alternatives, not a privilege escalation: a valid
        # registration or host-issued access link can establish a viewer socket. If a
        # logged-in user is from the wrong org, we still allow a valid event-specific link
        # to admit them as a guest rather than letting the unrelated JWT block the share link.
        registration = _registration_from_reg_token(reg, event_id, db)
        # ZST-EC-001 ORG-010, enforced here rather than as a router dependency. The HTTP
        # adapter (services/org_state.require_operational_org_access, applied to the
        # organization/events/commercial/deliveries routers in main.py) needs a `Request` and
        # HTTPBearer, neither of which exists in a WebSocket scope — applying it to this
        # router made every live socket 500 in dependency resolution. Calling the same policy
        # core keeps the rule identical while letting the refusal travel as a close code.
        #
        # Same semantics as the HTTP gate, deliberately: only a SIGNED-IN caller is subject to
        # it (a registration/access-link visitor has not claimed to belong to an organization,
        # so `user is None` passes through untouched, exactly as the dependency does), and the
        # verdict is keyed on the caller's own org, not the event's.
        org_blocked = None
        if user is not None:
            org = db.get(Organization, user.org_id) if user.org_id else None
            org_blocked = org_state.blocked_reason(org, websocket.url.path)
    finally:
        db.close()
    # Org isolation + per-event authorization happen BEFORE any envelope is sent, so an
    # unauthorized socket never sees application data. We still `accept()` right before each
    # rejection: a WebSocket close code can only reach the BROWSER once the handshake has
    # completed — closing pre-accept is reported to the ASGI server as a bare HTTP 403 and
    # the browser's CloseEvent.code comes back as 1006 (spec-mandated for a failed handshake),
    # which silently defeats the client's FATAL_CODES-based reconnect-suppression
    # (useEventStream.js) and makes it retry an expired/invalid token forever.
    if user is None and registration is None and not link:
        if not await _accept(websocket, event_id):
            return
        # A genuine sign-in whose session has ENDED (idle, maximum length, signed out) says so
        # with the session-ended code, so the client signs out with the reason exactly as it
        # does for an HTTP 401. Anything else (no token, a forged or malformed one) is the
        # plain refusal it always was.
        claims = _token_claims(token)
        if claims and claims.get("sub"):
            try:
                verdict = await asyncio.to_thread(_session_verdict, claims["sub"], claims.get("sid"),
                                                  websocket.url.path)
            except Exception:  # noqa: BLE001 - e.g. a `sub` that is not a user id: plain refusal
                verdict = None
            if verdict is not None and verdict[0] == SESSION_ENDED_CLOSE_CODE:
                await websocket.close(code=SESSION_ENDED_CLOSE_CODE, reason=verdict[1])
                return
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired session")
        return

    if org_blocked is not None:
        # A restricted/suspended/deleted organization loses operational access, and running a
        # live event is operational access. 1008 (not 1011) on purpose: this is a deliberate
        # policy refusal the client must NOT retry, and useEventStream's FATAL_CODES already
        # treats it that way — retrying would hammer the socket for as long as the
        # restriction lasts.
        if not await _accept(websocket, event_id):
            return
        label = org_state.STATE_LABELS.get(org_blocked, org_blocked)
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION,
                              reason=f"This organization is {label}")
        return

    ctx = None
    if user is not None:
        ctx = await asyncio.to_thread(mod.resolve_ctx, event_id, user)
    # Admitted on the SIGN-IN (not on a registration or an access link): the connection stays
    # subject to that sign-in's session for as long as it is open (session_guard below).
    session_user_id = user.id if ctx is not None else None
    session_sid = (_token_claims(token) or {}).get("sid") if session_user_id else None
    if ctx is None and registration is not None:
        ctx = await asyncio.to_thread(mod.resolve_ctx_from_registration, event_id, registration)
    if ctx is None and link:
        # Final credential path for a private event Share URL. This is intentionally
        # resolved server-side before accept/snapshot so a direct socket URL cannot bypass
        # the same event-bound, revocable access-link rules as GET /events/{id}/watch.
        ctx = await asyncio.to_thread(mod.resolve_ctx_from_access_link, event_id, link)
    if ctx is None:
        if not await _accept(websocket, event_id):
            return
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Event not found")
        return
    if await bus.is_banned(ctx.event_id, ctx.identity):
        # A removed viewer trying to rejoin is a blocked join on the Audience page
        # (services/audience.py): reason and time only, de-duplicated in memory.
        await asyncio.to_thread(audience_svc.record_denial_by_id, ctx.event_id, "removed_by_host", ctx.identity)
        if not await _accept(websocket, event_id):
            return
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="You have been removed from this event")
        return

    if ctx.can_contribute:
        # A backstage session is time-boxed (invite join window + expiry) and revocable
        # independent of ban/org membership — checked once at connect, same as is_banned
        # above, not per-frame.
        session = await asyncio.to_thread(contributor.load_session_sync, ctx.event_id, ctx.user_id)
        gate_error = contributor.join_window_error(session, datetime.now(timezone.utc))
        if gate_error:
            if not await _accept(websocket, event_id):
                return
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=gate_error)
            return

    # Rehydrate this event's live settings before anyone joins, so a freshly-booted worker
    # applies the host's waiting-room / chat state instead of serving defaults.
    try:
        state = await broadcast.ensure_state(ctx)
    except Exception:  # noqa: BLE001 - see _connect_failed's docstring
        return await _connect_failed(websocket, event_id, ctx, "ensure_state")

    if not await _accept(websocket, event_id):
        return
    limiter = SlidingWindow(RATE_LIMIT, RATE_WINDOW)
    reaction_limiter = SlidingWindow(REACTION_LIMIT, REACTION_WINDOW)
    stop_limiter = SlidingWindow(STOP_LIMIT, STOP_WINDOW)

    async with bus.subscribe(ctx.event_id) as queue:
        # This connection is a participant too — one presence record per identity, so an
        # operator watching from two tabs still counts once.
        #
        # There is no longer a separate "moderator" presence label: the role was retired and
        # anyone who can run the audience is event staff, shown as "host". A connection whose
        # can_moderate comes from a legacy moderator assignment (models/event.
        # LEGACY_ASSIGNMENT_ROLES) is labelled "host" HERE, in presence only — that is a
        # roster badge and a waiting-room bypass, not an authorization. Its actual authority
        # is still ctx.can_host, which stays False, so it cannot reach any HOST_ONLY action.
        role = "host" if ctx.can_moderate else "speaker" if ctx.can_contribute else "viewer"
        conn_id = uuid.uuid4().hex   # this socket, among the identity's live connections
        # Watch time for the Audience page: when a viewer's connection closes, the part of it
        # spent admitted to the live stream is credited to their audience row (services/
        # audience.record_leave). Only a row GET /watch created when admitting them is ever
        # updated, so staff never count.
        connected_since = datetime.now(timezone.utc)
        # Everything up to and including the opening snapshot is guarded. It used to sit
        # OUTSIDE the try below (which only starts at the receive loop), so a failure in
        # any of it - Redis unreachable, a slow DB, LiveKit token minting, a payload that
        # will not serialise - escaped the endpoint entirely. The browser then saw an
        # ABNORMAL close rather than a deliberate one, which is not in useEventStream's
        # FATAL_CODES, so the client reconnected forever and the console sat on
        # "Offline - <n>" with no snapshot: can_host never arrives, so the UI falls back
        # to its unauthorised defaults and claims the host is not assigned. Closing
        # deliberately gives the client something it can reason about, and puts the real
        # reason in the server log instead of nowhere.
        try:
            if ctx.can_contribute:
                await asyncio.to_thread(contributor.mark_connected, ctx.event_id, ctx.user_id)
            # Waiting room holds plain attendees for the host to admit; staff never wait.
            waiting = bool(state.get("waiting_room")) and role == "viewer"
            # Registered BEFORE the presence upsert: an older socket of this identity closing
            # concurrently must already see this one, or it would remove the presence just
            # written (services/bus.py, "live connections per identity").
            await bus.connection_open(ctx.event_id, ctx.identity, conn_id)
            rec = await bus.presence_upsert(ctx.event_id, ctx.identity, {
                "name": ctx.name, "role": role, "waiting": waiting,
                "muted": False, "speaking": False, "hand": False, "quality": "excellent",
                **agent,
            })
            await websocket.send_json(bus.envelope("moderator", "snapshot", await mod.snapshot(ctx)))
            await bus.publish(ctx.event_id, "participants", "participant.join", rec)
            if waiting:
                # Surfaces in the host console's waiting-room queue.
                await bus.publish(ctx.event_id, "stage", "waiting.join", rec)
        except (WebSocketDisconnect, RuntimeError):
            return   # client went away mid-handshake; nothing to report to anyone
        except Exception:  # noqa: BLE001 - see the comment above
            return await _connect_failed(websocket, event_id, ctx, "snapshot", accepted=True)

        async def writer():
            """Only this task writes to the socket, so sends never interleave.

            One thing this loop watches for itself: a "session"/"removed" envelope
            addressed to THIS identity (published by moderation._participant_action on
            participant.remove / participant.ban — see services/moderation.py). It's
            broadcast to every connection on the event like anything else on the bus, but
            only the matching connection is meant to act on it — deliver it, then close
            this socket from the server side with the same policy-violation code the
            connect path already uses for a banned rejoin attempt, so a removed viewer
            can't just keep sitting on the page with a live socket to a room they were
            just kicked out of. useEventStream.js already treats that code as fatal and
            does not retry.

            The other: this connection's own session guard ending it (_SessionEnded). The
            client is told why, then the socket closes — 4401 for an ended sign-in (the client
            signs out), 1008 for a restricted organization, 1011 (retryable) for a session that
            could not be verified."""
            while True:
                env = await queue.get()
                if isinstance(env, _SessionEnded):
                    if env.code == SESSION_ENDED_CLOSE_CODE:
                        await websocket.send_json(bus.envelope("session", "ended", {"reason": env.reason}))
                    await websocket.close(code=env.code, reason=env.reason)
                    return
                await websocket.send_json(env)
                if (
                    env.get("channel") == "session"
                    and env.get("type") == "removed"
                    and env.get("data", {}).get("identity") == ctx.identity
                ):
                    await websocket.close(
                        code=status.WS_1008_POLICY_VIOLATION,
                        reason=env["data"].get("reason") or "Removed from event",
                    )
                    return

        async def session_guard():
            """Re-check the sign-in this connection was admitted on, every
            SESSION_RECHECK_SECONDS, and end the connection when it no longer holds. Reads only;
            never extends the session (only POST /auth/session/activity does)."""
            failures = 0
            while True:
                await asyncio.sleep(SESSION_RECHECK_SECONDS)
                try:
                    verdict = await asyncio.to_thread(_session_verdict, session_user_id, session_sid,
                                                      websocket.url.path)
                    failures = 0
                except Exception:  # noqa: BLE001 - a DB blip is not a verdict on the session
                    failures += 1
                    log.warning("live socket session re-check failed for event %s (%d in a row)",
                                event_id, failures, exc_info=True)
                    if failures < SESSION_RECHECK_FAILURE_LIMIT:
                        continue
                    verdict = (status.WS_1011_INTERNAL_ERROR, "Session could not be verified")
                if verdict is not None:
                    await queue.put(_SessionEnded(*verdict))
                    return

        pump = asyncio.create_task(writer())
        guard = asyncio.create_task(session_guard()) if session_user_id else None
        try:
            while True:
                try:
                    frame = await asyncio.wait_for(websocket.receive_json(), timeout=IDLE_TIMEOUT)
                except ValueError:
                    # Malformed JSON (JSONDecodeError subclasses ValueError). One bad frame
                    # is not a reason to drop an operator mid-event.
                    continue
                if not isinstance(frame, dict):
                    continue
                action = frame.get("action")

                if action == "ping":
                    # Round-trip latency + liveness. Answered on THIS socket only and
                    # exempt from the rate limit, so a heartbeat can't be throttled out.
                    await bus.session_record_heartbeat(ctx.event_id, ctx.identity)
                    await bus.connection_touch(ctx.event_id, ctx.identity, conn_id)
                    # Keeps an admitted viewer counted as present for capacity protection
                    # (services/admission.py). Refreshes only; it never admits anyone.
                    await bus.admission_touch(ctx.event_id, ctx.identity)
                    await websocket.send_json(bus.envelope("moderator", "pong", {"t": frame.get("t")}))
                    continue

                if not budget_for(action, limiter, reaction_limiter, stop_limiter).allow():
                    if action not in SILENT_OVER_BUDGET:
                        await websocket.send_json(bus.envelope("moderator", "error", {
                            "action": action, "message": "Slow down — too many actions"}))
                    continue

                error = await mod.dispatch(ctx, action, frame.get("payload") or {})
                if error:
                    await websocket.send_json(bus.envelope("moderator", "error", {"action": action, "message": error}))
        except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError):
            pass
        except Exception:  # noqa: BLE001 — log and close cleanly rather than 500 a socket
            log.exception("live socket failed for event %s", event_id)
        finally:
            pump.cancel()
            if guard is not None:
                guard.cancel()
            # Presence is per identity; this was one of its sockets. Only the last one to close
            # takes the person out of the room (and the counts) — another tab, the console
            # beside the watch page, or a reconnect that is already back keeps them present.
            remaining = await bus.connection_close(ctx.event_id, ctx.identity, conn_id)
            if remaining == 0:
                gone = await bus.presence_remove(ctx.event_id, ctx.identity)
                if gone:
                    await bus.publish(ctx.event_id, "participants", "participant.leave", gone)
            else:
                task = asyncio.create_task(_drop_if_abandoned(ctx.event_id, ctx.identity))
                _rechecks.add(task)
                task.add_done_callback(_rechecks.discard)
            if role == "viewer":
                await asyncio.to_thread(audience_svc.record_leave_by_id, ctx.event_id, ctx.identity,
                                        connected_since)
            if ctx.can_contribute:
                await asyncio.to_thread(contributor.mark_disconnected, ctx.event_id, ctx.user_id)


# ── LiveKit webhooks ──────────────────────────────────────────────────────────
# The only server-side source of room truth. Rooms are named `event_<uuid>` (see
# moderation.Ctx.room); anything else is another feature's room and is ignored.
# ponytail: the host studio still opens `stream_<id>` rooms (routers/streams.py) — point
# it at `event_<event_id>` and its participants show up here with no further work.

_TRACK_EVENTS = {"track_published": True, "track_unpublished": False}


@router.post("/webhooks/livekit", include_in_schema=False)
async def livekit_webhook(request: Request, authorization: str = Header(None)):
    receiver = livekit.webhook_receiver()
    if receiver is None:
        # Unsigned bodies are never trusted, so refuse rather than accept-and-ignore.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "LiveKit is not configured")
    body = (await request.body()).decode()
    try:
        evt = receiver.receive(body, authorization)
    except Exception:  # noqa: BLE001 — a bad signature is a 401, not a 500
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid LiveKit webhook signature")

    kind = evt.event

    # Resolved via our own LiveIngressEndpoint row (by ingress_id), not evt.room: an
    # ingress-only lifecycle event can fire before any publisher has connected, and
    # IngressInfo does not reliably carry room_name until one does.
    if kind in ("ingress_started", "ingress_ended") and evt.ingress_info:
        updated = await asyncio.to_thread(broadcast.record_ingress_status, evt.ingress_info)
        if updated:
            ingress_event_id, data = updated
            await bus.publish(ingress_event_id, "moderator", "ingress.status", data)
            verb = "connected" if kind == "ingress_started" else "disconnected"
            await mod.feed_activity(ingress_event_id, "system", f"Live input {data['title']} {verb}", persist=True)
        return {"ok": True, "event": kind}

    event_id = mod.event_id_from_room(evt.room.name if evt.room else None)
    if not event_id:
        return {"ignored": evt.event}

    p = evt.participant
    # A secondary connection (a host's own console, or a contributor's return-feed monitor —
    # see services/livekit.py's secondary()/primary()) connects under a TAGGED identity so it
    # doesn't evict that same user's primary one. Presence must still be keyed by the PRIMARY
    # identity — otherwise a host's own publish shows up as a phantom separate participant,
    # and health_of() reports "No media is being published" over a broadcast that's actually
    # fine (see test_livekit_identity.py's test_tagged_identity_resolves_back_to_its_owner
    # docstring). primary() is a safe no-op on every other identity shape (guest/guest-link/
    # viewer/ingress/plain user id), so it's applied unconditionally here.
    identity = livekit.primary(p.identity) if p else None

    if kind == "participant_joined" and p:
        # A JOIN may be a first arrival or a RECONNECT, and the two need different defaults.
        #
        # This used to write role="viewer", muted=False unconditionally, so a promoted
        # speaker who dropped for three seconds came back demoted in the roster while
        # `on_stage` (untouched by the patch) stayed true — a participant who was
        # simultaneously a viewer and on stage. The defaults below are therefore applied only
        # to somebody we have never seen; an existing row keeps the state moderation gave it.
        prior = next((r for r in await bus.presence_all(event_id)
                      if r.get("identity") == identity), None)
        patch = {"name": p.name or identity, "quality": "excellent"}
        if prior is None:
            patch.update({"role": "viewer", "on_stage": False, "muted": False,
                          "speaking": False, "hand": False})
        rec = await bus.presence_upsert(event_id, identity, patch)

        # Re-apply the PUBLISH GRANT, not the microphone.
        #
        # livekit.set_stage works through UpdateParticipant, which applies to the live
        # participant session. A reconnect is a new session whose permissions come from the
        # TOKEN — and a viewer's token is minted can_publish=False (routers/events.py), so a
        # speaker silently came back unable to publish while the console still showed them on
        # stage. Restoring it here is what makes "still a speaker after a blip" true.
        #
        # Deliberately only the permission: no microphone is captured, and the browser still
        # requires an explicit click before any track is published again.
        if prior is not None and prior.get("on_stage") and evt.room:
            restored = await livekit.set_stage(evt.room.name, p.identity, True)
            if not restored:
                log.warning("could not restore stage permission for %s in %s after rejoin",
                            identity, evt.room.name)

        await bus.publish(event_id, "participants", "participant.join", rec)
        await mod.feed_activity(event_id, "join", f"{rec['name']} joined the event")

    elif kind == "participant_left" and p:
        rec = await bus.presence_remove(event_id, identity)
        if rec:
            await bus.publish(event_id, "participants", "participant.leave", rec)
            await mod.feed_activity(event_id, "leave", f"{rec.get('name')} left the event")

    elif kind in _TRACK_EVENTS and p:
        rec = await bus.presence_upsert(event_id, identity, {"publishing": _TRACK_EVENTS[kind]})
        await bus.publish(event_id, "participants", "participant.update", rec)
        # LiveKit's server-side mute (services.livekit.mute_participant) only mutes the
        # tracks that existed at the moment it was called — it has no memory of "this
        # identity should stay muted." A track (re)published afterward (a reconnect, an
        # ICE restart, a renegotiation after a brief network blip, or simply the mute
        # call landing before the track finished publishing) always starts UNMUTED at the
        # SFU, so audio quietly starts flowing again a few seconds later while the console
        # still shows the mute icon as on — presence, not LiveKit, is what the UI trusts.
        # Presence is the source of truth for "should this identity be muted right now",
        # so re-assert the enforcement on every fresh publish rather than only at the
        # moment an operator clicked mute.
        if kind == "track_published" and rec.get("muted"):
            # Result intentionally discarded: the track was just announced by the webhook,
            # so MUTE_NO_TRACKS here would only mean a race with LiveKit's own bookkeeping,
            # and the next publish event re-applies it anyway.
            await livekit.mute_participant(evt.room.name, p.identity, True)

    elif kind in ("room_started", "room_finished"):
        started = kind == "room_started"
        if started:
            await bus.publish(event_id, "moderator", "room.status", {"live": True})
            await mod.feed_activity(event_id, "system", "Broadcast room opened", persist=True)
        else:
            # Auto recovery: a room can end because the last publisher dropped, not because
            # the host ended the broadcast. If our session still says live, DON'T tear the
            # broadcast down — flag it degraded and wait for the publisher to come back.
            # Clearing presence here would also wipe the waiting-room queue.
            state = await bus.state_get(event_id)
            recovering = state.get("status") in ("live", "paused")
            await bus.publish(event_id, "moderator", "room.status",
                              {"live": False, "recovering": recovering})
            if recovering:
                await bus.publish(event_id, "broadcast", "broadcast.health", {
                    "level": "down", "issues": ["Media room dropped — waiting for the publisher to reconnect"],
                    "recovering": True,
                })
                await mod.feed_activity(event_id, "system", "Media room dropped — auto-recovery armed", persist=True)
            else:
                await bus.presence_clear(event_id)
                await mod.feed_activity(event_id, "system", "Stream ended", persist=True)

    elif kind == "egress_updated":
        # Intermediate progress only. Deliberately NOT folded into the branch below: that
        # one treats "not egress_started" as "ended" and calls record_egress_result, so
        # adding this event there would let a mid-flight STARTING -> ACTIVE transition
        # finalise the row and declare a recording complete while it is still running.
        #
        # Final authority stays with egress_ended (and, when that is never delivered, with
        # broadcast.reconcile_stuck_recording asking LiveKit directly). Here we only relay
        # the live status so the console can show real progress.
        status = broadcast.egress_status_name(evt.egress_info) if evt.egress_info else None
        await bus.publish(event_id, "recording", "recording.progress",
                          {"egress_id": getattr(evt.egress_info, "egress_id", None),
                           "status": status})

    elif kind in ("egress_started", "egress_ended"):
        recording = kind == "egress_started"
        await bus.publish(event_id, "moderator", "recording.status", {"recording": recording})
        await mod.feed_activity(event_id, "recording", "Recording started" if recording else "Recording finished", persist=True)
        if not recording:
            # The ONLY place the real file size and final status exist — until now they
            # were dropped, so LiveRecording.size_bytes stayed NULL and the console could
            # never say whether a recording was actually captured.
            updated = await asyncio.to_thread(broadcast.record_egress_result, evt.egress_info)
            if updated:
                await bus.publish(event_id, "recording", "recording.update", updated)

    return {"ok": True, "event": kind}