// Bug report #3: "The application footer displays an outdated copyright year rather than the
// current year (2026)." Expected: "The footer copyright notice should dynamically reflect the
// current year (2026)."
//
// ── THE BUG ────────────────────────────────────────────────────────────────────────────
// Three footers wrote the year as a literal: the viewer watch page and the event registration
// page said "© 2024", and the sign-in layout said "© 2026" (right this year, stale on 1 Jan).
// The Developer Platform and Support & Status footers already read the clock, which is the fix
// applied here to the other three.
//
// Each footer is rendered with the clock set to 2026 (the reported year) and to years either
// side of it, so a literal year cannot pass by coincidence. Only Date is faked; React's timers
// stay real.
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  errMsg: (e, fallback) => e?.response?.data?.detail || e?.message || fallback || "Error",
}));
vi.mock("../auth/AuthContext", () => ({ useAuth: () => ({ user: null }) }));
vi.mock("../hooks/useEventStream", () => ({
  default: () => ({ status: "open", closeReason: null, latency: 12, attempt: 0,
                    send: vi.fn(() => true), disconnect: vi.fn() }),
}));
vi.mock("../hooks/useKeepAwake", () => ({ default: () => {} }));
vi.mock("../hooks/useLiveKitViewer", async (importOriginal) => {
  const { resolveQuality } = await importOriginal();
  const mediaRef = { current: null };
  return {
    resolveQuality,
    default: () => ({
      mediaRef, connected: true, reconnecting: false,
      hasVideo: true, hasAudio: true, error: null,
      videoLayers: [], hasVideoPublication: true, quality: "auto", selectQuality: vi.fn(),
      micOn: false, micError: null, toggleMic: vi.fn(), enableMic: vi.fn(), micLive: false,
    }),
  };
});
vi.mock("../utils/sound", () => ({ playAlertChime: vi.fn(), unlockAudio: vi.fn() }));
vi.mock("../ui/Toast", () => ({ notify: { error: vi.fn(), success: vi.fn(), alert: vi.fn() } }));

import api from "../api";
import { ThemeProvider } from "../theme/ThemeContext";
import AuthLayout from "../layouts/AuthLayout";
import AuthCard from "./auth/AuthCard";
import EventRegistration from "./EventRegistration";
import EventWatch from "./watch/EventWatch";

const EVENT_ID = "6b0f7f8e-2a51-4a7e-9a39-1f1f3c7d2b10";
const LIVE = {
  id: EVENT_ID, title: "Q4 product launch", status: "live", visibility: "public",
  host_name: "Vihari", organization_name: "Northwind",
  chat_enabled: true, qa_enabled: true, polls_enabled: true,
  reactions_enabled: true, raise_hand_enabled: true, registered: true,
  room: "event_1", livekit_token: "lk", livekit_url: "wss://example",
};

const at = (iso) => vi.setSystemTime(new Date(iso));

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  sessionStorage.clear();
  vi.useFakeTimers({ toFake: ["Date"] });
});
afterEach(() => vi.useRealTimers());

const footer = (container) => container.querySelector("footer");

function renderWatch() {
  vi.mocked(api.get).mockImplementation((url) =>
    Promise.resolve({ data: url.includes("/watch") ? LIVE : {} }));
  return render(
    <ThemeProvider>
      <MemoryRouter initialEntries={[`/events/${EVENT_ID}/watch`]}>
        <Routes><Route path="/events/:eventId/watch" element={<EventWatch />} /></Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

const renderRegistration = () => render(
  <MemoryRouter initialEntries={["/e/2"]}>
    <Routes><Route path="/e/:id" element={<EventRegistration />} /></Routes>
  </MemoryRouter>,
);

const renderSignIn = () => render(
  <MemoryRouter initialEntries={["/login"]}>
    <Routes>
      <Route element={<AuthLayout />}>
        <Route path="/login" element={<AuthCard tabs title="Welcome back" />} />
      </Route>
    </Routes>
  </MemoryRouter>,
);

const YEARS = [
  ["the reported year", "2026-12-05T10:00:00Z", "2026"],
  ["a later year", "2027-01-01T00:30:00Z", "2027"],
  ["an earlier year", "2025-06-15T12:00:00Z", "2025"],
];

describe("the viewer watch page footer", () => {
  it.each(YEARS)("shows %s", async (_label, now, year) => {
    at(now);
    const { container } = renderWatch();
    await screen.findByRole("button", { name: /^Chat/ });
    // THE BUG: "© 2024 ZoikoStream. All rights reserved."
    expect(footer(container)).toHaveTextContent(`© ${year} ZoikoStream. All rights reserved.`);
  });
});

describe("the event registration page footer", () => {
  it.each(YEARS)("shows %s", (_label, now, year) => {
    at(now);
    const { container } = renderRegistration();
    expect(footer(container)).toHaveTextContent(`© ${year} ZoikoStream. All rights reserved.`);
  });
});

describe("the sign-in layout footer", () => {
  it.each(YEARS)("shows %s", (_label, now, year) => {
    at(now);
    const { container } = renderSignIn();
    expect(footer(container)).toHaveTextContent(`© ${year} Zoiko Tech Inc.`);
  });
});

describe("no footer is left on a hard-coded year", () => {
  it("every '©' in the app's source is followed by the clock, not a literal year", async () => {
    const { readFileSync, readdirSync, statSync } = await import("node:fs");
    const { join, resolve } = await import("node:path");
    const root = resolve(__dirname, "..");
    const files = [];
    const walk = (dir) => readdirSync(dir).forEach((name) => {
      const p = join(dir, name);
      if (statSync(p).isDirectory()) walk(p);
      else if (/\.jsx?$/.test(name) && !/\.test\./.test(name)) files.push(p);
    });
    walk(root);
    const literal = files.flatMap((f) =>
      readFileSync(f, "utf8").split("\n")
        .filter((line) => /(©|&copy;)\s*(19|20)\d\d\b/.test(line))
        .map((line) => `${f.slice(root.length)}: ${line.trim()}`));
    expect(literal).toEqual([]);
  });
});
