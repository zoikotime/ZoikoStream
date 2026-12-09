// Bug #15: an organization where nothing went live in the window reads 0 watch time and 0
// attendees, not "2m 54s" and 1.
//
// The figures themselves come from the server (server/test_analytics_prelive_watch_time.py
// pins that a pre-show visit is no longer counted). What the screens must then do is show
// that measured zero AS a zero: the expected result is "0m 0s / 0". The Overview's Avg watch
// tile only ever averaged events with positive watch time, so a window whose only telemetry
// measured nobody on air fell through to "—" and "No watch-time telemetry in this window" -
// the same reading as a window with no telemetry at all.
import { configure, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

configure({ asyncUtilTimeout: 8000 });
vi.setConfig({ testTimeout: 30000 });

vi.mock("../../api", async (importOriginal) => {
  const real = await importOriginal();
  return { ...real, default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() } };
});
vi.mock("../../ui/Toast", () => ({
  notify: { error: vi.fn(), success: vi.fn(), alert: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

import api from "../../api";
import { ThemeProvider } from "../../theme/ThemeContext";
import Analytics from "./Analytics";
import AudienceAccess from "./AudienceAccess";

// GET /organization/analytics for the reported organization once the pre-show visit is no
// longer counted: one event, telemetry recorded, nobody watched on air.
const REPORT = {
  id: "e1", event: "Q4 product launch", date: "2026-12-07", viewers: 0,
  watch_hours: 0, total_watch_seconds: 0, average_watch_seconds: 0,
  engagement: null, measurement_state: "measured_zero",
  chat_count: 0, question_count: 0, reaction_count: 0,
};
const ANALYTICS = {
  range: "30d", timezone: "UTC",
  summary: { peak_viewers_summed: 0, watch_hours: 0, total_watch_seconds: 0, peak: 0, engagement: null },
  trends: { viewership: [], watch_time: [] }, top_events: [],
  reports: [REPORT],
  devices: null, locations: null, traffic_sources: null,
};
const QOE = { total: { sessions: 0, playback_starts: 0, failed_sessions: 0, failures: [] } };

// GET /organization/audience-attendance for the same organization.
const ATTENDANCE = {
  range: "30d", unique_attendees: 0, returning: 0, avg_watch_minutes: 0,
  show_rate: null, unique_attendees_estimated: true, avg_watch_minutes_estimated: true,
  show_rate_basis: "private_invited_events_only",
};

let analytics = ANALYTICS;
let attendance = ATTENDANCE;

const serve = () =>
  vi.mocked(api.get).mockImplementation((url, cfg) => {
    const data = {
      "/organization/analytics": analytics,
      "/organization/playback/qoe": QOE,
      "/organization/audience-attendance": attendance,
      "/organization/audience-summary": {
        range: cfg?.params?.range, events: 1, registration_required: 1,
        registrations: 2, at_capacity: 0, events_with_capacity: 0,
      },
      "/organization/audience-insights": {
        range: cfg?.params?.range, viewers: 0, geography: [], geography_known: 0,
        geography_unknown: 0, device_mix: [],
        device_breakdown: { browsers: [], operating_systems: [], clients: [] },
        registration_attendance: { applicable: true, registered: 2, attended: 0, rate: 0 },
        blocked_join_attempts: { total: 0, reasons: [] },
      },
      "/events": { items: [], total: 0 },
    }[url];
    return Promise.resolve({ data: data ?? {} });
  });

const open = (Page, path) =>
  render(
    <ThemeProvider>
      <MemoryRouter initialEntries={[path]}>
        <Page />
      </MemoryRouter>
    </ThemeProvider>
  );

const tile = (name) => screen.getByRole("group", { name });
const fact = (label) => screen.getByText(label).closest("div");

beforeEach(() => {
  vi.clearAllMocks();
  analytics = ANALYTICS;
  attendance = ATTENDANCE;
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: query === "(prefers-reduced-motion: reduce)",
    media: query, onchange: null,
    addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  }));
  serve();
});

describe("Overview: Avg watch time", () => {
  it("reads 0m 00s when the window's telemetry measured nobody watching on air", async () => {
    open(Analytics, "/organization/analytics");
    await screen.findAllByText("Event Peak Viewers");
    const avg = tile("Avg watch time");
    expect(await within(avg).findByText("0m 00s")).toBeInTheDocument();
    expect(within(avg).getByText("Telemetry recorded; nobody watched")).toBeInTheDocument();
    expect(within(avg).queryByText("—")).not.toBeInTheDocument();
    expect(within(tile("Playback starts")).getByText("0")).toBeInTheDocument();
  });

  it("still says no telemetry, with a dash, when nothing was measured at all", async () => {
    analytics = {
      ...ANALYTICS,
      summary: { ...ANALYTICS.summary, watch_hours: null, total_watch_seconds: null },
      reports: [{ ...REPORT, watch_hours: null, total_watch_seconds: null,
        average_watch_seconds: null, measurement_state: "unmeasured" }],
    };
    open(Analytics, "/organization/analytics");
    await screen.findAllByText("Event Peak Viewers");
    const avg = tile("Avg watch time");
    expect(within(avg).getByText("No watch-time telemetry in this window")).toBeInTheDocument();
    expect(within(avg).queryByText("0m 00s")).not.toBeInTheDocument();
  });

  it("averages only the events people watched: a measured zero alongside does not dilute it", async () => {
    analytics = {
      ...ANALYTICS,
      reports: [
        REPORT,
        { ...REPORT, id: "e2", event: "Town hall", viewers: 3, measurement_state: "measured",
          total_watch_seconds: 900, average_watch_seconds: 300, watch_hours: 0.25 },
      ],
    };
    open(Analytics, "/organization/analytics");
    await screen.findAllByText("Event Peak Viewers");
    const avg = tile("Avg watch time");
    expect(await within(avg).findByText("5m 00s")).toBeInTheDocument();
    expect(within(avg).getByText("Per viewer, weighted across 1 event")).toBeInTheDocument();
  });
});

describe("Attendance", () => {
  it("reads 0 attendees and 0m, not a dash, for a measured zero", async () => {
    open(AudienceAccess, "/organization/audience");
    await screen.findByText("Estimated attendees");
    expect(within(fact("Estimated attendees")).getByText("0")).toBeInTheDocument();
    expect(await within(fact("Average watch time")).findByText("0m")).toBeInTheDocument();
    expect(within(fact("Average watch time")).queryByText("—")).not.toBeInTheDocument();
  });

  it("keeps the dash for a window with no sampled viewer data", async () => {
    attendance = { ...ATTENDANCE, avg_watch_minutes: null };
    open(AudienceAccess, "/organization/audience");
    expect(await screen.findByText("No sampled viewer data for this window")).toBeInTheDocument();
    expect(within(fact("Average watch time")).getByText("—")).toBeInTheDocument();
  });
});
