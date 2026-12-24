// Pre-push audit (Dec 24, 2026): the shared countdown on a computer whose clock is wrong, and
// leaving the studio when the event ends. The real host console and the real useLiveEvent run
// here; only the socket, the media devices and LiveKit are stand-ins. The server keeps its own
// clock (serverNow), so this computer's can be set wrong without the server noticing.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const socket = vi.hoisted(() => ({ arrive: null, sent: [] }));
vi.mock("../../hooks/useEventStream", () => ({
  default: (_eventId, onEnvelope) => {
    socket.arrive = onEnvelope;
    return {
      status: "open", closeReason: null, latency: 9, attempt: 0, disconnect: () => {},
      send: (action) => {
        socket.sent.push(action);
        return true;
      },
    };
  },
}));
vi.mock("../../api", () => ({
  default: {
    get: vi.fn(() => Promise.resolve({ data: {} })),
    post: vi.fn(() => Promise.resolve({ data: {} })),
  },
  errMsg: String,
  API_BASE: "",
  AUTH_EXPIRED_EVENT: "x",
}));
vi.mock("../../hooks/useMediaPreview", () => ({
  default: () => ({ videoRef: () => {}, active: false, phase: "idle", error: null, devices: {}, actual: null }),
}));
vi.mock("../../hooks/useLiveKitPublish", () => ({ default: () => ({ isPublishing: false }) }));
vi.mock("../../auth/useSessionKeeper", () => ({ useSessionHold: () => {}, default: () => {} }));
vi.mock("../../auth/AuthContext", () => ({
  useAuth: () => ({ user: { id: "u1", role: "org_admin", full_name: "Host" }, logout: () => {} }),
}));
vi.mock("../../ui/Toast", () => ({
  notify: { error: vi.fn(), success: vi.fn(), info: vi.fn(), alert: vi.fn(), warning: vi.fn() },
}));
vi.mock("../../components/host/HostPanel", () => ({ default: () => null }));
vi.mock("../../components/host/HostHeader", () => ({ default: () => null }));
vi.mock("../../components/host/SummaryCards", () => ({ default: () => null }));

import { notify } from "../../ui/Toast";
import HostDashboard from "./Dashboard";

const START = Date.parse("2026-12-24T10:00:00Z");
let zero;
const serverNow = () => START + (performance.now() - zero);
const setClock = (secondsOff) => vi.setSystemTime(serverNow() + secondsOff * 1000);
const deadline = (seconds) => new Date(serverNow() + seconds * 1000).toISOString();

const arrive = (channel, type, data) =>
  act(() => socket.arrive({ channel, type, data, ts: serverNow() / 1000 }));
const snapshot = (over = {}) => arrive("moderator", "snapshot", {
  event: { id: "e1", title: "Town Hall", status: "published" }, can_host: true, can_moderate: true,
  broadcast: { status: "preview", settings: {} }, ...over,
});
const update = (status, over = {}) => arrive("broadcast", "broadcast.update", { status, ...over });
const countdown = (seconds, until = deadline(seconds)) => {
  arrive("broadcast", "broadcast.countdown", { until, seconds });
  return until;
};
// A quarter second at a time, as the countdown ticks, so every render in between happens.
const pass = async (seconds) => {
  for (let i = 0; i < seconds * 4; i += 1) await act(async () => vi.advanceTimersByTime(250));
};
const goLives = () => socket.sent.filter((a) => a === "broadcast.golive").length;
const inStudio = () => !screen.queryByText("left the studio");

function openConsole() {
  render(
    <MemoryRouter initialEntries={["/host/dashboard?event=e1"]}>
      <Routes>
        <Route path="/host/dashboard" element={<HostDashboard />} />
        <Route path="/host/live/:eventId" element={<HostDashboard />} />
        <Route path="*" element={<p>left the studio</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.useFakeTimers();
  zero = performance.now();
  setClock(0);
  socket.sent = [];
  vi.clearAllMocks();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("the countdown does not depend on this computer's clock", () => {
  it.each([["eight seconds fast", 8], ["eight seconds slow", -8], ["right", 0], ["a day fast", 86400]])(
    "goes live once, when the countdown ends, with a clock that is %s", async (_label, off) => {
      setClock(off);
      openConsole();
      snapshot();
      countdown(5);
      expect(screen.getByText("Going live in")).toBeInTheDocument();
      expect(screen.getByText("5")).toBeInTheDocument();
      await pass(4.75);
      expect(goLives()).toBe(0);
      await pass(0.25);
      expect(goLives()).toBe(1);
      await pass(20);
      expect(goLives()).toBe(1);
    });

  it("still ends on time when the computer corrects its clock halfway through", async () => {
    setClock(8);
    openConsole();
    snapshot();
    countdown(10);
    await pass(3);
    setClock(0);
    await pass(6.75);
    expect(goLives()).toBe(0);
    await pass(0.25);
    expect(goLives()).toBe(1);
  });

  it("picks up a running countdown after a refresh, on a clock eight seconds fast", async () => {
    setClock(8);
    openConsole();
    snapshot({ countdown_until: deadline(4) });
    expect(screen.getByText("4")).toBeInTheDocument();
    await pass(3.75);
    expect(goLives()).toBe(0);
    await pass(0.25);
    expect(goLives()).toBe(1);
  });
});

describe("late, expired and spent countdowns", () => {
  it.each([["fast", 8], ["slow", -8]])(
    "one that already ended before the console opened does nothing on a %s clock", async (_label, off) => {
      setClock(off);
      openConsole();
      snapshot({ countdown_until: deadline(-3) });
      expect(screen.queryByText("Going live in")).toBeNull();
      await pass(15);
      expect(goLives()).toBe(0);
    });

  it("one that arrives late is counted down on screen, never an instant Go Live", async () => {
    openConsole();
    snapshot();
    const until = deadline(5);
    await pass(8);
    countdown(5, until);
    expect(goLives()).toBe(0);
    expect(screen.getByText("5")).toBeInTheDocument();
    await pass(5);
    expect(goLives()).toBe(1);
  });

  it("a refused Go Live is not sent again by a re-render or a reconnect", async () => {
    openConsole();
    snapshot();
    const until = countdown(5);
    await pass(5);
    arrive("host", "broadcast.error", { error: "Cannot go live", code: "blocked" });
    await pass(5);
    snapshot({ countdown_until: until });
    await pass(5);
    expect(goLives()).toBe(1);
  });

  it("a reconnect halfway keeps the same countdown and still goes live once", async () => {
    setClock(8);
    openConsole();
    snapshot();
    const until = countdown(5);
    await pass(2);
    snapshot({ countdown_until: until });
    expect(screen.getByText("3")).toBeInTheDocument();
    await pass(10);
    expect(goLives()).toBe(1);
  });

  it("one overtaken by a manual Go Live can't put a paused broadcast back on air", async () => {
    openConsole();
    snapshot();
    const until = countdown(30);
    update("live");
    update("paused");
    snapshot({
      event: { id: "e1", status: "live" }, broadcast: { status: "paused", settings: {} }, countdown_until: until,
    });
    expect(screen.queryByText("Going live in")).toBeNull();
    await pass(35);
    expect(goLives()).toBe(0);
  });

  it("a new countdown after a spent one works", async () => {
    openConsole();
    snapshot();
    countdown(5);
    await pass(5);
    arrive("host", "broadcast.error", { error: "Cannot go live", code: "blocked" });
    countdown(5);
    await pass(5);
    expect(goLives()).toBe(2);
  });
});

describe("leaving the studio when the event ends", () => {
  const onAir = (over = {}) => snapshot({
    event: { id: "e1", status: "live" }, broadcast: { status: "live", settings: {} }, ...over,
  });
  const ENDED = { event: { id: "e1", status: "ended" }, broadcast: { status: "preview", settings: {} } };

  function pressEnd() {
    const button = () => screen.getAllByRole("button")
      .find((b) => /End the broadcast and stop any recording/.test(b.getAttribute("aria-label") || b.title));
    fireEvent.click(button());
    fireEvent.click(button()); // confirm
    expect(socket.sent).toContain("broadcast.end");
  }

  it("its own End Event, confirmed", () => {
    openConsole();
    onAir();
    pressEnd();
    expect(inStudio()).toBe(true);
    update("ended", { ended_reason: "host" });
    expect(inStudio()).toBe(false);
    expect(notify.info).not.toHaveBeenCalled();
  });

  it("its own End Event, refused: stays", () => {
    openConsole();
    onAir();
    pressEnd();
    arrive("moderator", "error", { action: "broadcast.end", message: "Slow down" });
    expect(inStudio()).toBe(true);
  });

  it.each(["paused", "live"])("a co-host's '%s' landing between End and its confirmation", (status) => {
    openConsole();
    onAir();
    pressEnd();
    update(status);
    expect(inStudio()).toBe(true);
    update("ended", { ended_reason: "host" });
    expect(inStudio()).toBe(false);
  });

  it("a co-host ends the event: leaves, and says why", () => {
    openConsole();
    onAir();
    update("ended", { ended_reason: "host" });
    expect(inStudio()).toBe(false);
    expect(notify.info).toHaveBeenCalledWith(expect.stringMatching(/has ended/));
  });

  it("both press End and the co-host's wins: the refusal does not strand this host", () => {
    openConsole();
    onAir();
    pressEnd();
    arrive("moderator", "error", { action: "broadcast.end", message: "There's no broadcast to end" });
    update("ended", { ended_reason: "host" });
    expect(inStudio()).toBe(false);
  });

  it("the confirmation arrives after the console gave up waiting", async () => {
    openConsole();
    onAir();
    pressEnd();
    await pass(13);
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/may still be on air/), expect.anything());
    expect(inStudio()).toBe(true);
    update("ended", { ended_reason: "host" });
    expect(inStudio()).toBe(false);
  });

  it("the confirmation was lost with the connection: the reconnect settles it", () => {
    openConsole();
    onAir();
    pressEnd();
    snapshot(ENDED);
    expect(inStudio()).toBe(false);
    expect(notify.info).not.toHaveBeenCalled();
  });

  it("a reconnect while the event is still on air keeps waiting for the answer", () => {
    openConsole();
    onAir();
    pressEnd();
    onAir();
    expect(inStudio()).toBe(true);
    update("ended", { ended_reason: "host" });
    expect(inStudio()).toBe(false);
  });

  it("a co-host ended it while this console was disconnected", () => {
    openConsole();
    onAir();
    snapshot(ENDED);
    expect(inStudio()).toBe(false);
  });

  it("stays for a pause, an emergency stop, a view-only console and an event opened after it ended", () => {
    const cases = [
      () => { onAir(); update("paused"); },
      () => { onAir(); update("ended", { ended_reason: "emergency_stop" }); },
      () => { onAir({ can_host: false }); update("ended", { ended_reason: "host" }); },
      () => { snapshot(ENDED); },
    ];
    for (const happen of cases) {
      openConsole();
      happen();
      expect(inStudio()).toBe(true);
      cleanup();
    }
  });
});
