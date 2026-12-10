// Bug report #19: "A reconnect prompt remains visible or outdated after connection state
// changes." Expected: "The reconnect prompt should automatically dismiss or update once the
// network connection is restored or the session state changes."
//
// ── THE BUG ────────────────────────────────────────────────────────────────────────────
// The viewer's banner (pages/watch/controlPlaneNotice.js) is a pure function of this hook's
// `status`, and the status only ever changed inside the socket's own callbacks. Three
// connection changes never reached it:
//
//   * the network came back: nothing listened for it, so the banner sat on "Live connection
//     unavailable — still retrying…" until the next backoff tick, up to ~20 s later;
//   * the page paused the socket (a viewer moved to the capacity wait): the socket was closed
//     but the last verdict stayed, so "Reconnecting…" stayed up while nothing was reconnecting;
//   * the page closed the socket on purpose (Leave Event): disconnect() set "offline", which
//     the banner reads as "still retrying in the background" — about a socket nobody retries.
//
// Each case is asserted through controlPlaneNotice, i.e. the words the viewer actually sees.
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", () => ({ API_BASE: "http://api.test", AUTH_EXPIRED_EVENT: "zoiko:auth-expired" }));

import useEventStream from "./useEventStream";
import { controlPlaneNotice } from "../pages/watch/controlPlaneNotice";

const EVENT = "aaaaaaaa-0000-4000-8000-00000000000a";

let sockets = [];
class FakeSocket {
  static OPEN = 1;
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    sockets.push(this);
  }
  send() {}
  close() { this.readyState = 3; }
  open() { act(() => { this.readyState = FakeSocket.OPEN; this.onopen?.(); }); }
  drop(code = 1006) { act(() => { this.readyState = 3; this.onclose?.({ code, reason: "" }); }); }
}
const latest = () => sockets.at(-1);

beforeEach(() => {
  sockets = [];
  localStorage.setItem("token", "viewer-jwt");
  globalThis.WebSocket = FakeSocket;
  vi.useFakeTimers();
});
afterEach(() => {
  vi.useRealTimers();
  localStorage.clear();
  delete globalThis.WebSocket;
});

const mount = (paused = false) =>
  renderHook(({ p }) => useEventStream(EVENT, () => {}, undefined, undefined, { paused: p }),
    { initialProps: { p: paused } });

const banner = (result) => controlPlaneNotice(result.current.status, result.current.closeReason);
const advance = async (ms = 20000) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); };
const networkBack = () => act(() => { window.dispatchEvent(new Event("online")); });

/** A session that worked, then lost the network for long enough to read "offline". */
async function goOffline(result) {
  latest().open();
  for (let i = 0; i < 5; i += 1) { latest().drop(); await advance(); }
  latest().drop();
  expect(result.current.status).toBe("offline");
  expect(banner(result).text).toMatch(/still retrying/);
}

// ── the network comes back ─────────────────────────────────────────────────────────────

describe("when the network is restored", () => {
  it("reconnects at once instead of waiting out the backoff, and the banner clears", async () => {
    const { result } = mount();
    await goOffline(result);
    const before = sockets.length;

    networkBack();

    // THE BUG: no new attempt until the backoff timer (up to ~20 s) fired.
    expect(sockets.length).toBe(before + 1);
    latest().open();
    expect(result.current.status).toBe("open");
    expect(banner(result)).toBeNull();
  });

  it("does the same from 'reconnecting'", () => {
    const { result } = mount();
    latest().open();
    latest().drop();
    expect(banner(result).text).toMatch(/Reconnecting/);
    const before = sockets.length;

    networkBack();
    expect(sockets.length).toBe(before + 1);
    latest().open();

    expect(banner(result)).toBeNull();
    expect(result.current.attempt).toBe(0);
  });

  it("makes exactly one new attempt, not one more when the old timer fires", async () => {
    const { result } = mount();
    latest().open();
    latest().drop();
    networkBack();
    const after = sockets.length;
    latest().open();

    await advance();

    expect(sockets.length).toBe(after);
    expect(result.current.status).toBe("open");
  });

  it("leaves an open connection alone", () => {
    mount();
    latest().open();
    networkBack();
    expect(sockets).toHaveLength(1);
  });

  it("does not open a second socket while a handshake is in flight", () => {
    mount();
    networkBack();
    expect(sockets).toHaveLength(1);
  });

  it("does nothing after the page has gone", async () => {
    const { result, unmount } = mount();
    await goOffline(result);
    const before = sockets.length;
    unmount();
    networkBack();
    expect(sockets.length).toBe(before);
  });

  it("if the restored network still can't reach the server, the banner keeps saying so", () => {
    const { result } = mount();
    latest().open();
    latest().drop();
    networkBack();
    latest().drop();
    expect(result.current.status).toBe("reconnecting");
    expect(banner(result).text).toMatch(/Reconnecting/);
  });

  it("is never retried after a refusal (1008)", () => {
    const { result } = mount();
    act(() => latest().onclose?.({ code: 1008, reason: "Invalid or expired session" }));
    networkBack();
    expect(sockets).toHaveLength(1);
    expect(result.current.status).toBe("unauthorized");
  });
});

// ── the page pauses the socket (capacity wait) ─────────────────────────────────────────

describe("when the page pauses the connection", () => {
  it("drops a 'Reconnecting…' banner that no longer describes anything", () => {
    const { result, rerender } = mount();
    latest().open();
    latest().drop();
    expect(banner(result).text).toMatch(/Reconnecting/);

    rerender({ p: true });

    // THE BUG: still "Reconnecting to live chat and updates…" for a socket that was closed.
    expect(result.current.status).not.toBe("reconnecting");
    expect(banner(result)).toBeNull();
  });

  it("drops an 'offline, still retrying' banner too", async () => {
    const { result, rerender } = mount();
    await goOffline(result);

    rerender({ p: true });

    expect(banner(result)).toBeNull();
    expect(result.current.attempt).toBe(0);
  });

  it("retries nothing while paused", async () => {
    const { rerender } = mount();
    latest().open();
    latest().drop();
    const before = sockets.length;
    rerender({ p: true });
    await advance();
    act(() => { window.dispatchEvent(new Event("online")); });
    expect(sockets.length).toBe(before);
  });

  it("connects again when the pause lifts", () => {
    const { result, rerender } = mount();
    latest().open();
    latest().drop();
    rerender({ p: true });

    rerender({ p: false });
    latest().open();

    expect(result.current.status).toBe("open");
  });

  it("keeps a refusal: pausing does not hide why chat is unavailable", () => {
    const { result, rerender } = mount();
    act(() => latest().onclose?.({ code: 1008, reason: "Invalid or expired session" }));
    rerender({ p: true });
    expect(result.current.status).toBe("unauthorized");
    expect(banner(result).tone).toBe("error");
  });
});

// ── the page closes the socket on purpose (Leave Event) ────────────────────────────────

describe("when the page disconnects on purpose", () => {
  it("does not claim to be retrying", async () => {
    const { result } = mount();
    latest().open();

    act(() => result.current.disconnect());

    // THE BUG: "Live connection unavailable — still retrying in the background."
    expect(banner(result)).toBeNull();
    await advance();
    expect(sockets).toHaveLength(1);
  });

  it("is not reopened by the network coming back", () => {
    const { result } = mount();
    latest().open();
    act(() => result.current.disconnect());
    networkBack();
    expect(sockets).toHaveLength(1);
  });

  it("is no longer open, so nothing tries to send on it", () => {
    const { result } = mount();
    latest().open();
    act(() => result.current.disconnect());
    expect(result.current.status).not.toBe("open");
    expect(result.current.send("chat.send", {})).toBe(false);
  });
});
