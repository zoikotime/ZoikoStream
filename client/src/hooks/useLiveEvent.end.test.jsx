// Bug report (Dec 23, 2026) #3: End Event and Emergency stop appeared to do nothing, under a
// stack of repeated error toasts. End now has an answer: confirmed, refused, or none at all.
import { act, renderHook, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const socket = vi.hoisted(() => ({ onEnvelope: null, send: null }));
vi.mock("./useEventStream", () => ({
  default: (_eventId, onEnvelope) => {
    socket.onEnvelope = onEnvelope;
    return { status: "open", closeReason: null, latency: 20, attempt: 0, send: socket.send, disconnect: () => {} };
  },
}));
vi.mock("../api", () => ({
  default: { get: vi.fn(() => Promise.resolve({ data: { items: [] } })) },
  errMsg: (e) => e?.message ?? "error",
}));
vi.mock("../ui/Toast", () => ({
  notify: { error: vi.fn(), success: vi.fn(), info: vi.fn(), alert: vi.fn(), warning: vi.fn() },
}));

import { notify } from "../ui/Toast";
import useLiveEvent, { INITIAL_LIVE_STATE, reducer } from "./useLiveEvent";

const env = (channel, type, data = {}) => ({ channel, type, data, ts: 0 });
const wrapper = ({ children }) => (
  <MemoryRouter initialEntries={["/host/dashboard?event=e1"]}>{children}</MemoryRouter>
);
const arrive = (...args) => act(() => socket.onEnvelope(env(...args)));

function open() {
  const view = renderHook(() => useLiveEvent(), { wrapper });
  arrive("moderator", "snapshot", { event: { id: "e1", status: "live" }, broadcast: { status: "live" } });
  return view;
}

beforeEach(() => {
  vi.clearAllMocks();
  socket.send = vi.fn(() => true);
});
afterEach(() => vi.useRealTimers());

describe("End Event", () => {
  it("is done only when the server confirms", async () => {
    const { result } = open();
    act(() => result.current.sendEnd());
    expect(socket.send).toHaveBeenCalledWith("broadcast.end", {});
    expect(result.current.state.ending).toBe("pending");
    arrive("broadcast", "broadcast.update", { status: "ended" });
    await waitFor(() => expect(result.current.state.ending).toBe("done"));
  });

  it("goes back to normal, with the reason, when the server refuses", () => {
    const { result } = open();
    act(() => result.current.sendEnd());
    arrive("moderator", "error", { action: "broadcast.end", message: "There's no broadcast to end" });
    expect(result.current.state.ending).toBeNull();
    expect(notify.error).toHaveBeenCalledWith("There's no broadcast to end", { id: "live-error:broadcast.end" });
  });

  it("says the event has not ended when there is no connection", () => {
    socket.send = vi.fn(() => false);
    const { result } = open();
    act(() => result.current.sendEnd());
    expect(result.current.state.ending).toBeNull();
    expect(notify.error.mock.calls[0][0]).toMatch(/NOT ended/);
  });

  it("does not wait for ever for an answer", () => {
    const { result } = open();
    vi.useFakeTimers();
    act(() => result.current.sendEnd());
    act(() => vi.advanceTimersByTime(12_500));
    expect(result.current.state.ending).toBeNull();
    expect(notify.error.mock.calls[0][0]).toMatch(/may still be on air/);
  });

  // A host does leave when a co-host ends the event: pages/host/hostConsoleLive.test.jsx.
  it("a view-only console stays when somebody else ends the broadcast", () => {
    const { result } = open();
    arrive("broadcast", "broadcast.update", { status: "ended" });
    expect(result.current.state.ending).toBeNull();
    expect(result.current.state.broadcast.status).toBe("ended");
  });
});

describe("repeated refusals", () => {
  it("of one control share one toast instead of stacking", () => {
    open();
    for (let i = 0; i < 5; i += 1) {
      arrive("host", "broadcast.error", { error: "Cannot go live: speaker not ready" });
      arrive("moderator", "error", { action: "broadcast.golive", message: "Slow down — too many actions" });
    }
    const ids = new Set(notify.error.mock.calls.map(([, opts]) => opts?.id));
    expect([...ids]).toEqual(["live-error:broadcast.golive"]);
  });
});

describe("a stop clears what was pending", () => {
  const counting = { ...INITIAL_LIVE_STATE, countdownUntil: "2026-12-24T10:00:05Z", goLivePending: true };

  it("emergency stop before going live cancels the countdown and the Go Live", () => {
    const s = reducer(counting, env("broadcast", "broadcast.stopped", { message: "Nothing was on air." }));
    expect(s).toMatchObject({ countdownUntil: null, goLivePending: false, goLiveError: null });
  });

  it("any broadcast change spends the countdown that led to it", () => {
    expect(reducer(counting, env("broadcast", "broadcast.update", { status: "live" })).countdownUntil).toBeNull();
  });
});
