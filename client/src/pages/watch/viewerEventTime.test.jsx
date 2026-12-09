// Bug report #1 and #2, on the real viewer page (EventWatch) with the same mocks the other
// viewer suites use (api, socket, LiveKit hook).
//
// #1: the banner printed the start sliced out of the UTC ISO string ("05:30", no zone)
//     above a pre-event card saying "11:00 AM GMT+5:30" — and the About tab said
//     "05:30 (UTC)". All three now come from formatEventTimes, in the viewer's own zone,
//     labelled.
// #2: the waiting room's countdown said "Event ends in 602 HRS" for an event weeks away. It
//     says "Event starts in" until the event is live, then "Event ends in".
//
// The viewer's zone is pinned per test through process.env.TZ (Node re-reads it on change),
// so these run the same on any machine.
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const stream = vi.hoisted(() => ({ send: null }));
const lk = vi.hoisted(() => ({ state: {} }));

vi.mock("../../api", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  errMsg: (e, fallback) => e?.response?.data?.detail || e?.message || fallback || "Error",
}));
vi.mock("../../auth/AuthContext", () => ({ useAuth: () => ({ user: null }) }));
vi.mock("../../hooks/useEventStream", () => ({
  default: () => ({ status: "open", closeReason: null, latency: 12, attempt: 0, send: stream.send, disconnect: vi.fn() }),
}));
vi.mock("../../hooks/useKeepAwake", () => ({ default: () => {} }));
vi.mock("../../hooks/useLiveKitViewer", async (importOriginal) => {
  const { resolveQuality } = await importOriginal();
  const mediaRef = { current: null };
  return { resolveQuality, default: () => ({ mediaRef, ...lk.state }) };
});
vi.mock("../../utils/sound", () => ({ playAlertChime: vi.fn(), unlockAudio: vi.fn() }));
vi.mock("../../ui/Toast", () => ({ notify: { error: vi.fn(), success: vi.fn(), alert: vi.fn(), info: vi.fn() } }));

import api from "../../api";
import { ThemeProvider } from "../../theme/ThemeContext";
import EventWatch from "./EventWatch";
import { formatEventTimes } from "./viewerLanguage";

const EVENT_ID = "8a1f4f0e-3c2b-4f7e-9d1a-2b3c4d5e6f70";
// The report's event: 30 Dec 2026, 11:00–15:00 IST, stored as 05:30–09:30 UTC.
const START = "2026-12-30T05:30:00Z";
const END = "2026-12-30T09:30:00Z";
// 5 Dec 2026 (the report's "current date"), exactly 602:45:08 before the start.
const NOW = new Date("2026-12-05T02:44:52Z");

const BASE = {
  id: EVENT_ID, title: "Q4 product launch", visibility: "private", category: null,
  host_name: "Naveen", organization_name: "Northwind", chat_enabled: true, qa_enabled: true,
  polls_enabled: true, reactions_enabled: true, raise_hand_enabled: true, registered: true,
  registration_required: false, not_started: true, expired: false, media_status: "live",
  status: "scheduled", start_time: START, end_time: END, livekit_token: null, livekit_url: null,
  room: null, admission: null, retry_after_seconds: null, replay_state: null, replay_available_until: null,
};
const LIVE = {
  ...BASE, status: "live", not_started: false, livekit_token: "lk", livekit_url: "wss://example",
  room: "event_1", admission: "admitted",
};

function serve(...payloads) {
  const queue = [...payloads];
  vi.mocked(api.get).mockImplementation(() => {
    const next = queue.length > 1 ? queue.shift() : queue[0];
    return Promise.resolve({ data: next });
  });
}

function renderWatch() {
  return render(
    <ThemeProvider>
      <MemoryRouter initialEntries={[`/events/${EVENT_ID}/watch`]}>
        <Routes>
          <Route path="/events/:eventId/watch" element={<EventWatch />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>
  );
}

// ICU puts a narrow no-break space before AM/PM; compare the way a reader sees it.
const plain = (s) => s.replace(/\s/g, " ");
const hero = () => within(screen.getByTestId("watch-hero"));
/** The About tab's Meta tile for `label` ("Date" / "Time"). */
const aboutTile = (label) => within(screen.getByText(label).parentElement);
/** The hours the countdown card labelled `label` shows (the banner's viewer chip uses the
 *  same number class, so this is scoped to the card). */
const countdownHours = (label) => screen.getByText(label).parentElement.querySelector(".zk-tnum").textContent;

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  sessionStorage.clear();
  stream.send = vi.fn(() => true);
  lk.state = {
    connected: true, reconnecting: false, hasVideo: true, hasAudio: true, error: null,
    videoLayers: [], hasVideoPublication: true, quality: "auto", selectQuality: vi.fn(),
    micOn: false, micError: null, toggleMic: vi.fn(), enableMic: vi.fn(), micLive: false,
    captions: { available: false, text: "" },
  };
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

describe("formatEventTimes — one zone for every field", () => {
  it("IST viewer: 05:30 UTC is 11:00 AM GMT+5:30, with the UTC line labelled", () => {
    vi.stubEnv("TZ", "Asia/Kolkata");
    const t = formatEventTimes(START, "en");
    expect(plain(t.time)).toBe("11:00 AM GMT+5:30");
    expect(plain(t.date)).toBe("Dec 30, 2026");
    expect(plain(t.local)).toBe("Wednesday, December 30, 2026 at 11:00 AM GMT+5:30");
    expect(plain(t.utc)).toBe("Dec 30, 2026, 05:30 UTC");
  });

  it("the local DATE follows the zone too, not the UTC calendar day", () => {
    vi.stubEnv("TZ", "America/New_York");
    const t = formatEventTimes("2026-12-30T03:00:00Z", "en");
    expect(plain(t.date)).toBe("Dec 29, 2026");
    expect(plain(t.time)).toBe("10:00 PM EST");
    expect(plain(t.local)).toContain("December 29, 2026");
    expect(plain(t.utc)).toBe("Dec 30, 2026, 03:00 UTC");
  });

  it("a UTC viewer still gets the zone named", () => {
    vi.stubEnv("TZ", "UTC");
    expect(plain(formatEventTimes(START, "en").time)).toBe("05:30 AM UTC");
  });

  it("returns null for a missing or unparseable time", () => {
    expect(formatEventTimes(null, "en")).toBeNull();
    expect(formatEventTimes("not-a-date", "en")).toBeNull();
  });
});

describe("bug #1 — the banner, the About tab and the pre-event card show one start time", () => {
  it("IST viewer: all three say 11:00 AM GMT+5:30 on Dec 30; no bare UTC 05:30 in the banner", async () => {
    vi.stubEnv("TZ", "Asia/Kolkata");
    serve(BASE);
    renderWatch();
    const card = await screen.findByTestId("state-pre-event");

    expect(hero().getByText("11:00 AM GMT+5:30")).toBeInTheDocument();
    expect(hero().getByText("Dec 30, 2026")).toBeInTheDocument();
    expect(hero().queryByText(/05:30/)).toBeNull();
    expect(hero().getByText("11:00 AM GMT+5:30").closest("time")).toHaveAttribute("datetime", START);

    expect(aboutTile("Time").getByText("11:00 AM GMT+5:30")).toBeInTheDocument();
    expect(aboutTile("Date").getByText("Dec 30, 2026")).toBeInTheDocument();
    expect(screen.queryByText(/\(UTC\)/)).toBeNull();

    // The pre-event card keeps its local line AND its labelled UTC line (§6.3).
    const local = within(card).getByText(/December 30, 2026 at 11:00 AM GMT\+5:30$/);
    expect(local.closest("time")).toHaveAttribute("datetime", START);
    expect(within(card).getByText("Dec 30, 2026, 05:30 UTC")).toBeInTheDocument();
  });

  it("the banner's time is exactly the time in the pre-event card, whatever the viewer's zone", async () => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    serve(BASE);
    renderWatch();
    const card = await screen.findByTestId("state-pre-event");
    const heroTime = plain(screen.getByTestId("watch-hero").querySelector("time").textContent);
    expect(heroTime).toBe("09:30 PM PST");
    expect(plain(within(card).getByText(/PST$/).textContent)).toContain(`December 29, 2026 at ${heroTime}`);
    expect(aboutTile("Time").getByText("09:30 PM PST")).toBeInTheDocument();
  });

  it("a viewer whose local day differs from the UTC day sees their own date in the banner", async () => {
    vi.stubEnv("TZ", "America/New_York");
    serve({ ...BASE, start_time: "2026-12-30T03:00:00Z", end_time: "2026-12-30T07:00:00Z" });
    renderWatch();
    await screen.findByTestId("state-pre-event");
    expect(hero().getByText("Dec 29, 2026")).toBeInTheDocument();
    expect(hero().getByText("10:00 PM EST")).toBeInTheDocument();
    expect(hero().queryByText("Dec 30, 2026")).toBeNull();
    expect(aboutTile("Date").getByText("Dec 29, 2026")).toBeInTheDocument();
  });

  it("the live page's banner uses the same labelled local time", async () => {
    vi.stubEnv("TZ", "Asia/Kolkata");
    serve(LIVE);
    renderWatch();
    await waitFor(() => expect(screen.getAllByText("LIVE").length).toBeGreaterThan(0));
    expect(hero().getByText("11:00 AM GMT+5:30")).toBeInTheDocument();
    expect(hero().queryByText(/05:30/)).toBeNull();
  });

  it("an event with no start time shows no date or time rather than a blank or a guess", async () => {
    serve({ ...BASE, start_time: null, end_time: null, not_started: false });
    renderWatch();
    await screen.findByTestId("state-pre-event");
    expect(screen.getByTestId("watch-hero").querySelector("time")).toBeNull();
    expect(screen.queryByText("Time")).toBeNull();
  });
});

describe("bug #2 — the waiting-room countdown says 'starts in' until the event is live", () => {
  it("a scheduled event weeks away reads 'Event starts in', counting to the start", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(NOW);
    serve(BASE);
    renderWatch();
    await screen.findByTestId("state-pre-event");
    expect(screen.getByText("Event starts in")).toBeInTheDocument();
    expect(screen.queryByText("Event ends in")).toBeNull();
    expect(countdownHours("Event starts in")).toBe("602"); // to the start; the old card counted 606 to the end
  });

  it("switches to 'Event ends in', counting to the end, once the event goes live (no refresh)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(NOW);
    serve(BASE, LIVE);
    renderWatch();
    await screen.findByTestId("state-pre-event");
    expect(screen.getByText("Event starts in")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(10_500); });
    await waitFor(() => expect(screen.getAllByText("LIVE").length).toBeGreaterThan(0));
    expect(screen.getByText("Event ends in")).toBeInTheDocument();
    expect(screen.queryByText("Event starts in")).toBeNull();
    expect(countdownHours("Event ends in")).toBe("606");
  });

  it("a viewer who opens early while the host is already live still sees 'starts in'", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(NOW);
    serve({ ...LIVE, not_started: true });
    renderWatch();
    await screen.findByTestId("state-pre-event");
    expect(screen.getByText("Event starts in")).toBeInTheDocument();
    expect(screen.queryByText("Event ends in")).toBeNull();
  });

  it("a host running late (start passed, not live) gets no 'ends in' countdown", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(new Date("2026-12-30T05:40:00Z"));
    serve({ ...BASE, not_started: false });
    renderWatch();
    await screen.findByTestId("state-pre-event");
    expect(screen.queryByText("Event ends in")).toBeNull();
    expect(screen.queryByText("Event starts in")).toBeNull();
  });
});
