// Operator Guide state: context, conversation, proposals. The server is authoritative for
// everything — this hook only mirrors what it returns and never infers permissions.
import { useCallback, useEffect, useRef, useState } from "react";
import { guideErrorMessage, isGuideOff, newIdempotencyKey, opGuide } from "./operatorGuideApi";

// How often an open page asks how things stand: what needs attention, and with it whether
// Guide is still on. While Guide is off, whether it is back.
const ATTENTION_POLL_MS = 60_000;
// Live Mode (§6.9): while Guide is open on a live event, context is re-read often enough that
// the Live banner appears and disappears with the broadcast, not minutes later.
const LIVE_REFRESH_MS = 15_000;
const LIVE = ["live", "degraded"];

const isContextNotice = (m) => m.intent === "context.change";

// The thread notice for a context change (§4.2), placed before the question it applies to.
function withNotice(messages, notice) {
  const rest = messages.filter((m) => !(isContextNotice(m) && m.id.startsWith("local-")));
  if (!notice) return rest;
  let at = rest.length;
  while (at > 0 && rest[at - 1].role !== "user") at -= 1;
  at = Math.max(at - 1, 0);
  return [...rest.slice(0, at), notice, ...rest.slice(at)];
}

export default function useOperatorGuide({ route, routeEventId, open = false }) {
  const [boot, setBoot] = useState(null);           // bootstrap payload
  const [bootError, setBootError] = useState(null);
  const [context, setContext] = useState(null);     // org / workspace / event / environment
  // A user-selected context event, remembered per console route: navigating to another page
  // falls back to that page's own event without an effect having to reset state.
  const [pin, setPin] = useState({ route: null, id: null });
  const pinnedEventId = pin.route === route ? pin.id : null;
  const setPinnedEventId = useCallback((id) => setPin({ route, id }), [route]);
  const [conversationId, setConversationId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(null);
  const [attention, setAttention] = useState({ count: 0, items: [] });
  const lastSent = useRef(null);
  // Bumped whenever another conversation takes over, so an answer still on its way to the
  // previous one is dropped instead of appearing in a chat that never asked for it.
  const epoch = useRef(0);
  const [bootTick, setBootTick] = useState(0);
  // Re-read what Guide is allowed to do, after its settings changed: turning it off must show.
  const refresh = useCallback(() => setBootTick((t) => t + 1), []);

  const eventId = pinnedEventId || routeEventId || null;

  // Whether Guide is on can be learned from any request, and requests overlap. Each takes a
  // number when it is sent, and an answer older than the newest one applied is dropped, so a
  // slow "on" from before Guide was switched off can't put it back online.
  const asked = useRef(0);
  const applied = useRef(0);
  const ask = useCallback(() => {
    asked.current += 1;
    return asked.current;
  }, []);
  const isNews = useCallback((n) => {
    if (n < applied.current) return false;
    applied.current = n;
    return true;
  }, []);
  // For any failed request: true when the reason is that Guide is off, which now shows.
  const wentOff = useCallback((e, n) => {
    if (!isGuideOff(e)) return false;
    if (isNews(n)) setBootError({ status: e.response.status, message: guideErrorMessage(e) });
    return true;
  }, [isNews]);

  // Read what Guide knows about this page. A `recheck` that fails keeps the last good answer,
  // unless what failed is Guide itself being off; a first read has nothing to keep.
  const load = useCallback((wanted, recheck) => {
    const n = ask();
    opGuide.bootstrap(route, eventId).then((data) => {
      if (!wanted() || !isNews(n)) return;
      setBoot(data);
      setContext(data.context);
      setAttention(data.attention || { count: 0, items: [] });
      setBootError(null);
    }).catch((e) => {
      if (!wanted() || wentOff(e, n) || recheck || !isNews(n)) return;
      setBootError({ status: e?.response?.status, message: guideErrorMessage(e) });
    });
  }, [route, eventId, ask, isNews, wentOff]);

  // Bootstrap whenever the console route or chosen event changes.
  useEffect(() => {
    let alive = true;
    load(() => alive, false);
    return () => {
      alive = false;
    };
  }, [load, bootTick]);

  // Not a Guide role: there is nothing to keep up to date.
  const refused = bootError?.status === 403;
  const offline = !!bootError && !refused;

  // A slow check while the tab is visible, and one as soon as it is looked at again; never an
  // animation. It carries the attention badge, and is how a page left open finds out that
  // somebody switched Guide off, or back on.
  useEffect(() => {
    if (refused) return undefined;
    let alive = true;
    const check = () => {
      if (document.visibilityState !== "visible") return;
      if (offline) {
        load(() => alive, true);
        return;
      }
      const n = ask();
      opGuide.attention().then((data) => alive && setAttention(data)).catch((e) => alive && wentOff(e, n));
    };
    const id = setInterval(check, ATTENTION_POLL_MS);
    document.addEventListener("visibilitychange", check);
    return () => {
      alive = false;
      clearInterval(id);
      document.removeEventListener("visibilitychange", check);
    };
  }, [refused, offline, load, ask, wentOff]);

  // Re-read context when Guide opens, then every LIVE_REFRESH_MS while it is open on a live
  // event and the tab is visible.
  const live = LIVE.includes(context?.event?.status);
  useEffect(() => {
    if (!open || refused) return undefined;
    let alive = true;
    const refresh = () => {
      if (document.visibilityState === "visible") load(() => alive, true);
    };
    refresh();
    const id = live ? setInterval(refresh, LIVE_REFRESH_MS) : null;
    return () => {
      alive = false;
      if (id) clearInterval(id);
    };
  }, [open, live, refused, load]);

  // `eventOverride` lets a just-chosen event apply to this request before state settles.
  const post = useCallback(async (body, userText, eventOverride) => {
    setPending(true);
    setError(null);
    if (userText) {
      setMessages((m) => [...m, { id: `local-${Date.now()}`, role: "user", text: userText }]);
    }
    const sentEvent = eventOverride || eventId || null;
    const mine = epoch.current;
    const n = ask();
    try {
      const res = await opGuide.send({
        route, event_id: sentEvent || undefined,
        conversation_id: conversationId || undefined, ...body,
      });
      if (epoch.current !== mine) return null;
      setConversationId(res.conversation_id);
      if (res.context) {
        setContext(res.context);
        // An event named in the message (or reused by a follow-up) stays the context for the
        // conversation instead of silently reverting on the next turn (§4.2).
        const now = res.context.event?.id;
        if (now && now !== sentEvent) setPinnedEventId(now);
      }
      setMessages((m) => [...withNotice(m, res.context_notice), res.message]);
      return res;
    } catch (e) {
      if (!wentOff(e, n) && epoch.current === mine) setError(guideErrorMessage(e));
      return null;
    } finally {
      if (epoch.current === mine) setPending(false);
    }
  }, [route, eventId, conversationId, setPinnedEventId, ask, wentOff]);

  const send = useCallback((text, eventOverride) => {
    const clean = (text || "").trim();
    if (!clean || pending) return null;
    lastSent.current = clean;
    return post({ text: clean }, clean, eventOverride);
  }, [post, pending]);

  // A Guide-rendered choice: pick an event (then re-ask), or run a structured action.
  const choose = useCallback((option, block) => {
    if (block.kind === "event" && option.value?.event_id) {
      setPinnedEventId(option.value.event_id);
      if (block.resend && lastSent.current) {
        post({ text: lastSent.current }, lastSent.current, option.value.event_id);
      }
      return;
    }
    if (option.value?.action_id) {
      post({ action: { action_id: option.value.action_id, params: option.value.params || {} } }, option.label);
    }
  }, [post, setPinnedEventId]);

  const runStructured = useCallback((apply) => post(
    { action: { action_id: apply.action_id, params: apply.params || {} } }, apply.label,
  ), [post]);

  // Proposals: the key is generated once per confirm click and reused on retry of the SAME
  // click, so a network retry can never execute twice.
  const updateProposal = useCallback((card) => {
    setMessages((m) => m.map((msg) => {
      const blocks = msg.payload?.blocks;
      if (!blocks?.some((b) => b.type === "proposal" && b.id === card.id)) return msg;
      return { ...msg, payload: { ...msg.payload, blocks: blocks.map((b) => (b.type === "proposal" && b.id === card.id ? card : b)) } };
    }));
  }, []);

  const confirm = useCallback(async (proposal) => {
    const key = newIdempotencyKey();
    const n = ask();
    try {
      const card = await opGuide.confirm(proposal.id, key);
      updateProposal(card);
      return card;
    } catch (e) {
      const message = guideErrorMessage(e);
      updateProposal({ ...proposal, status: "error", error: message });
      wentOff(e, n);
      return null;
    }
  }, [updateProposal, ask, wentOff]);

  const cancel = useCallback(async (proposal) => {
    const n = ask();
    try {
      updateProposal(await opGuide.cancel(proposal.id));
    } catch (e) {
      updateProposal({ ...proposal, error: guideErrorMessage(e) });
      wentOff(e, n);
    }
  }, [updateProposal, ask, wentOff]);

  const newConversation = useCallback(() => {
    epoch.current += 1;
    setPending(false);
    setConversationId(null);
    setMessages([]);
    setError(null);
  }, []);

  const loadConversation = useCallback(async (id) => {
    const mine = epoch.current;
    const n = ask();
    try {
      const data = await opGuide.conversation(id);
      if (epoch.current !== mine) return; // a new chat was started while this one loaded
      epoch.current += 1;
      setPending(false);
      setConversationId(data.id);
      setMessages(data.messages);
      setError(null);
    } catch (e) {
      if (!wentOff(e, n)) setError(guideErrorMessage(e));
    }
  }, [ask, wentOff]);

  // Choosing an event mid-conversation is shown in the thread at once (§4.2); the server's
  // own notice replaces this local one with the next answer.
  const selectEvent = useCallback((id, title) => {
    setPinnedEventId(id || null);
    if (title === undefined) return;
    setMessages((m) => (m.length === 0 ? m : [...m.filter((x) => !(isContextNotice(x) && x.id.startsWith("local-"))), {
      id: `local-ctx-${Date.now()}`, role: "guide", intent: "context.change",
      text: id ? `Context: now ${title}` : "Context: no event selected — answers now cover your organization.",
    }]));
  }, [setPinnedEventId]);

  return {
    boot, bootError, context, attention, messages, pending, error, conversationId,
    send, choose, runStructured, confirm, cancel, newConversation, loadConversation, selectEvent,
    setError, refresh,
  };
}
