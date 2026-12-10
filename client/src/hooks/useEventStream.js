import { useCallback, useEffect, useRef, useState } from "react";

import { API_BASE, AUTH_EXPIRED_EVENT } from "../api";
import { SESSION_END_MESSAGES, markSessionEnded, readToken } from "../auth/sessionStore";

// ONE WebSocket to a live event, carrying every logical channel (chat, participants,
// polls, q&a, announcements, activity, and the per-socket control channel still named
// "moderator" on the wire). See server/app/services/bus.py.
//
//   const { status, latency, send } = useEventStream(eventId, onEnvelope);
//
// Handles the three things that decide whether "never refresh the page" is actually true:
//   * reconnect — exponential backoff with jitter, so 500 consoles don't retry in lockstep
//   * liveness  — a ping every 15s; its pong gives the header a real latency number
//   * resync    — the server resends a full snapshot on every connect, so a reconnect
//                 repairs whatever was missed while offline instead of leaving stale panels
// ponytail: raw WebSocket, no socket.io — the server speaks plain JSON frames and the
// browser API already does framing. socket.io would add a client dep AND a server dep.

const PING_MS = 15000;
const MAX_BACKOFF_MS = 15000;
// 1008 = policy violation: the server rejected the token / event / a ban. Retrying that
// just loops, so we stop and surface it.
// 4401 = the sign-in this socket was opened with has ended (server/app/routers/live.py
// re-checks it while the socket is open: idle or maximum length reached, signed out, account
// disabled). The close reason is the session-end reason ("idle", "absolute", "revoked", ...).
const SESSION_ENDED = 4401;
const FATAL_CODES = new Set([1008, SESSION_ENDED]);

const wsUrl = (eventId, token, reg, link) => {
  const origin = API_BASE.replace(/^http/, "ws").replace(/\/$/, "");
  const params = new URLSearchParams();
  if (token) params.set("token", token);
  if (reg) params.set("reg", reg);
  if (link) params.set("link", link);
  return `${origin}/api/live/events/${eventId}/ws?${params.toString()}`;
};

// `regToken` is the anonymous-viewer counterpart to a login: the access token issued by
// POST /events/:id/register (self-serve name+email — see RegistrationGate / IdentifyForm).
// Either one is enough to open the socket; the server resolves whichever it gets into a
// Ctx (routers/live.py, moderation.resolve_ctx / resolve_ctx_from_registration).
//
// `paused` holds the socket closed without forgetting anything (the viewer page sets it while
// a viewer is waiting for capacity — pages/watch/EventWatch.jsx — so a waiting viewer is not
// in presence and is not counted as watching). Clearing it connects as usual.
export default function useEventStream(eventId, onEnvelope, regToken, linkToken, { paused = false } = {}) {
  // Read the session once at init: with no token there is nothing to connect to, and
  // starting in "unauthorized" avoids a pointless "connecting" flash.
  // From wherever "Remember me" put it (auth/sessionStore). The server checks the token's
  // session when the socket connects; heartbeats never extend it.
  const [token] = useState(() => readToken());
  const authKey = token || regToken || linkToken;
  // connecting | open | reconnecting | offline | unauthorized | closed (disconnect() was called)
  const [status, setStatus] = useState(authKey ? "connecting" : "unauthorized");
  // The server's close reason (e.g. a join-window/ban/invalid-session message) — only
  // meaningful alongside status === "unauthorized". Every other caller ignores it, so this
  // is purely additive.
  const [closeReason, setCloseReason] = useState(null);
  const [latency, setLatency] = useState(null);
  const [attempt, setAttempt] = useState(0);          // surfaces "retrying…" in the header

  // Switching to a DIFFERENT event opens a different socket, so the old one's verdict must
  // not describe it. Without this, opening Event B from an Event A console that had gone
  // "offline" (or was mid-reconnect) showed B as offline/reconnecting until its own
  // handshake landed — reporting a failure that belonged to another event.
  //
  // Adjusted during render rather than in an effect: this is React's documented "adjusting
  // state when a prop changes" pattern (the same one pages/watch/EventWatch.jsx uses for
  // its per-event reset), and it lands BEFORE the connect effect runs, so the first paint
  // for the new event is already correct instead of being corrected a frame later.
  const [connectedTo, setConnectedTo] = useState(eventId);
  if (eventId !== connectedTo) {
    setConnectedTo(eventId);
    setStatus(authKey ? "connecting" : "unauthorized");
    setAttempt(0);
    setCloseReason(null);
    setLatency(null);
  }

  // Bug #19: pausing closes the socket (the effect below cleans up), so a "reconnecting" or
  // "offline" verdict from before the pause no longer describes anything. Nothing retries
  // while paused, and the viewer page was showing "Reconnecting…" over the capacity wait.
  // Back to "connecting", which the pause lifting then settles. A refusal ("unauthorized")
  // is kept: it is still the reason chat is unavailable. Same render-time pattern as above.
  const [pausedSeen, setPausedSeen] = useState(paused);
  if (paused !== pausedSeen) {
    setPausedSeen(paused);
    if (paused && (status === "reconnecting" || status === "offline")) {
      setStatus("connecting");
      setAttempt(0);
    }
  }

  const socket = useRef(null);
  const manuallyClosed = useRef(false);
  const retryTimer = useRef(null);
  const pingTimer = useRef(null);
  const handler = useRef(onEnvelope);
  // Keep the latest callback without re-running the connect effect (which would drop
  // and re-open the socket on every parent render).
  useEffect(() => {
    handler.current = onEnvelope;
  });

  useEffect(() => {
    if (!eventId || !authKey || paused) return undefined;

    let closed = false;     // component unmounted / deps changed — stop reconnecting
    manuallyClosed.current = false;
    let retries = 0;
    // Has this socket EVER been open? "Reconnecting" is a claim about history — it says a
    // working connection was lost — and without this flag there was nothing to base that
    // claim on. A first attempt that failed took the same branch as a dropped session, so a
    // freshly created event whose first handshake did not land announced "Reconnecting to
    // the studio…" for a studio it had never reached.
    let everOpen = false;

    const connect = () => {
      retryTimer.current = null; // this attempt is the one a pending retry was waiting to make
      const ws = new WebSocket(wsUrl(eventId, token, regToken, linkToken));
      socket.current = ws;

      ws.onopen = () => {
        everOpen = true;
        retries = 0;
        setAttempt(0);
        setStatus("open");
        pingTimer.current = setInterval(() => {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ action: "ping", t: Date.now() }));
          }
        }, PING_MS);
      };

      ws.onmessage = (e) => {
        let env;
        try {
          env = JSON.parse(e.data);
        } catch {
          return; // a frame we can't parse is a frame we can't act on
        }
        if (env.type === "pong") {
          setLatency(Date.now() - (env.data?.t ?? Date.now()));
          return;
        }
        handler.current?.(env);
      };

      ws.onclose = (e) => {
        clearInterval(pingTimer.current);
        pingTimer.current = null;
        setLatency(null);
        if (closed || manuallyClosed.current) return;
        if (e.code === SESSION_ENDED) {
          // Exactly what a 401 from any HTTP call does (api.js): record why, and end the session
          // in AuthContext — which signs this tab out, tells the other tabs, and lets the route
          // guards send a protected page to /login. Never retried: the session is over.
          const reason = SESSION_END_MESSAGES[e.reason] ? e.reason : "reauth";
          setCloseReason(SESSION_END_MESSAGES[reason]);
          setStatus("unauthorized");
          // Only if this socket's sign-in is still the tab's sign-in (same rule as api.js):
          // the end of a session the user has since replaced must not end the new one.
          if (token && readToken() === token) {
            markSessionEnded(reason);
            window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT, { detail: { reason } }));
          }
          return;
        }
        if (FATAL_CODES.has(e.code)) {
          setCloseReason(e.reason || null);
          setStatus("unauthorized");
          return;
        }
        retries += 1;
        setAttempt(retries);
        // Still "connecting" until a connection has actually existed. Retrying the FIRST
        // handshake is part of connecting, not a reconnect — and the distinction is the
        // whole point of the word: an operator reading "Reconnecting" is being told
        // something broke, which on a brand-new event is simply untrue.
        // Repeated failure still escalates to "offline" either way, so a studio that
        // genuinely cannot be reached is never dressed up as a connection in progress.
        setStatus(retries > 4 ? "offline" : everOpen ? "reconnecting" : "connecting");
        // Jitter matters at scale: without it every console that dropped on the same
        // server blip reconnects in the same millisecond and knocks it over again.
        const wait = Math.min(1000 * 2 ** (retries - 1), MAX_BACKOFF_MS) * (0.7 + Math.random() * 0.6);
        retryTimer.current = setTimeout(connect, wait);
      };
    };

    // Bug #19: the browser says the network is back. A retry waiting out its backoff (up to
    // ~20 s) is made now instead, so "Reconnecting…" / "still retrying" clears as soon as the
    // connection really is back, not on the next tick. Only when a retry is pending: never
    // beside an open socket or a handshake in flight, and never after a refusal, a deliberate
    // disconnect or the page going away (none of those leaves a retry scheduled).
    const onOnline = () => {
      if (closed || manuallyClosed.current || retryTimer.current === null) return;
      clearTimeout(retryTimer.current);
      connect();
    };
    window.addEventListener("online", onOnline);

    connect();
    return () => {
      closed = true;
      window.removeEventListener("online", onOnline);

      clearTimeout(retryTimer.current);
      clearInterval(pingTimer.current);

      retryTimer.current = null;
      pingTimer.current = null;

      socket.current?.close();
      socket.current = null;
    };
  }, [eventId, token, regToken, linkToken, authKey, paused]);

  const send = useCallback((action, payload = {}) => {
    const ws = socket.current;
    if (ws?.readyState !== WebSocket.OPEN) return false;
    ws.send(JSON.stringify({ action, payload }));
    return true;
  }, []);

  const disconnect = useCallback(() => {
    manuallyClosed.current = true;

    clearTimeout(retryTimer.current);
    clearInterval(pingTimer.current);

    retryTimer.current = null;
    pingTimer.current = null;

    socket.current?.close(1000, "Viewer left event");
    socket.current = null;

    setLatency(null);
    // Not "offline": the viewer banner reads that as "still retrying in the background", and
    // a socket closed on purpose is never retried (bug #19).
    setStatus("closed");
  }, []);

  return { status, closeReason, latency, attempt, send, disconnect };
}
