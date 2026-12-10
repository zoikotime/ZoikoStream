// Audience Access renders counted rows, or says it could not count them.
//
// Every figure on this page was either real-but-unset or not wired at all. "Registrations"
// and every event's "Registered" cell printed an em dash for an organization that really did
// have registrations, because `registered_count` existed nowhere in the backend — the page
// read a field nothing produced. The other three KPIs were genuinely real and genuinely zero
// for that org, which is a different thing and is pinned here so nobody "fixes" them.
//
// The distinction these tests exist to protect: 0 is a measurement, — is the absence of one.
// An API failure must never become a zero.
import { configure, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

configure({ asyncUtilTimeout: 8000 });
vi.setConfig({ testTimeout: 30000 });

vi.mock("../../api", () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  errMsg: (e) => e?.message ?? "Something went wrong.",
}));
vi.mock("../../ui/Toast", () => ({ notify: { error: vi.fn(), success: vi.fn(), alert: vi.fn() } }));

const downloadCsv = vi.fn();
vi.mock("../../utils/export", () => ({ downloadCsv: (...a) => downloadCsv(...a) }));

import api from "../../api";
import { ThemeProvider } from "../../theme/ThemeContext";
import AudienceAccess from "./AudienceAccess";

const EVENTS = [
  { id: "e1", title: "Full House", status: "published", visibility: "public", registration_required: true,
    registration_limit: 10, registered_count: 10, start_time: "2026-09-16T12:11:00Z" },
  { id: "e2", title: "Nearly There", status: "published", visibility: "private", registration_required: true,
    registration_limit: 10, registered_count: 9, start_time: "2026-09-15T12:11:00Z" },
  { id: "e3", title: "Open Door", status: "published", visibility: "public", registration_required: false,
    registration_limit: null, registered_count: 0, start_time: "2026-09-14T12:11:00Z" },
];

const SUMMARY = {
  range: "30d", events: 3, registration_required: 2,
  registrations: 19, at_capacity: 1, events_with_capacity: 2,
};

const ATTENDANCE = {
  range: "30d", unique_attendees: 4, returning: 1, avg_watch_minutes: 2.5,
  show_rate: null, unique_attendees_estimated: true, avg_watch_minutes_estimated: true,
  show_rate_basis: "private_invited_events_only",
};

// GET /organization/audience-insights with real-looking counts (server/app/services/audience.py).
const INSIGHTS = {
  range: "30d", viewers: 10,
  geography: [
    { country_code: "IN", country_name: "India", viewers: 4, percentage: 50 },
    { country_code: "US", country_name: "United States", viewers: 2, percentage: 25 },
    { country_code: "GB", country_name: "United Kingdom", viewers: 1, percentage: 13 },
    { country_code: "DE", country_name: "Germany", viewers: 1, percentage: 13 },
  ],
  geography_known: 8, geography_unknown: 2,
  device_mix: [
    { device_type: "desktop", label: "Desktop", viewers: 6, percentage: 60 },
    { device_type: "mobile", label: "Mobile", viewers: 4, percentage: 40 },
  ],
  device_breakdown: {
    browsers: [{ browser: "chrome", label: "Chrome", viewers: 7, percentage: 70 },
               { browser: "safari", label: "Safari", viewers: 3, percentage: 30 }],
    operating_systems: [{ os: "windows", label: "Windows", viewers: 10, percentage: 100 }],
    clients: [{ client_type: "web", label: "Web browser", viewers: 10, percentage: 100 }],
  },
  registration_attendance: { applicable: true, registered: 4, attended: 2, rate: 50 },
  blocked_join_attempts: {
    total: 3,
    reasons: [{ reason: "invalid_invite", label: "Invalid or expired invitation", count: 2 },
              { reason: "event_full", label: "Registration full", count: 1 }],
  },
};

let failSummary = false;
let eventsTotal = 3;
let insights = INSIGHTS;
let failInsights = false;

const serve = () => {
  vi.mocked(api.get).mockImplementation((url, cfg) => {
    if (url === "/organization/audience-summary") {
      return failSummary
        ? Promise.reject(new Error("boom"))
        : Promise.resolve({ data: { ...SUMMARY, range: cfg?.params?.range } });
    }
    if (url === "/organization/audience-attendance") return Promise.resolve({ data: ATTENDANCE });
    if (url === "/organization/audience-insights") {
      return failInsights
        ? Promise.reject(new Error("boom"))
        : Promise.resolve({ data: { ...insights, range: cfg?.params?.range } });
    }
    if (url === "/events") {
      const q = cfg?.params?.q;
      const items = q
        ? EVENTS.filter((e) => e.title.toLowerCase().includes(q.toLowerCase()))
        : EVENTS;
      return Promise.resolve({ data: { items, total: q ? items.length : eventsTotal } });
    }
    return Promise.resolve({ data: {} });
  });
};

// The page navigates on row click, so it needs a Router in scope.
const renderPage = () =>
  render(
    <ThemeProvider>
      <MemoryRouter>
        <AudienceAccess />
      </MemoryRouter>
    </ThemeProvider>
  );

const listParams = () => {
  const calls = vi.mocked(api.get).mock.calls.filter(([u]) => u === "/events");
  return calls[calls.length - 1]?.[1]?.params;
};
const summaryParams = () => {
  const calls = vi.mocked(api.get).mock.calls.filter(([u]) => u === "/organization/audience-summary");
  return calls[calls.length - 1]?.[1]?.params;
};
// Rows live in the "Access by event" table; event titles also appear in Needs attention.
const accessTable = () => within(screen.getByRole("heading", { name: "Access by event" }).closest("section"));
const rowFor = (title) => accessTable().getByText(title).closest("tr");
// A KPI tile, by its label (KpiTile is a named group).
const card = (label) => screen.getByRole("group", { name: label });

beforeEach(() => {
  vi.clearAllMocks();
  downloadCsv.mockClear();
  failSummary = false;
  eventsTotal = 3;
  insights = INSIGHTS;
  failInsights = false;
  serve();
});

const insightsParams = () => {
  const calls = vi.mocked(api.get).mock.calls.filter(([u]) => u === "/organization/audience-insights");
  return calls[calls.length - 1]?.[1]?.params;
};
const block = (title) => screen.getByRole("region", { name: title });

// ── the KPI row ────────────────────────────────────────────────────────────────────────

describe("KPI row", () => {
  it("reads the dataset-wide summary rather than summing the page", async () => {
    renderPage();
    await accessTable().findByText("Full House");
    // The page holds 3 rows; the cards must come from the summary endpoint regardless.
    expect(summaryParams()).toBeTruthy();
    // Asserted as "a figure, not an em dash" rather than as the literal 19: StatCard renders
    // numbers through <Counter>, which tweens from 0 and only starts once
    // IntersectionObserver reports it in view — jsdom never fires that, so the digits on
    // screen are an artefact of the environment. The arithmetic itself is pinned in
    // server/test_org_audience_metrics.py against real rows.
    expect(within(card("Registrations")).queryByText("—")).not.toBeInTheDocument();
    expect(vi.mocked(api.get).mock.calls.some(([u]) => u === "/organization/audience-summary")).toBe(true);
  });

  it("keeps the governance card's small print legible on its dark fill (white/50 measured 4.22:1)", async () => {
    renderPage();
    await accessTable().findByText("Full House");
    expect(screen.getByText("View-only summary · policy-gated controls")).toHaveClass("text-white/60");
  });

  it("shows a real registration total, not an em dash", async () => {
    renderPage();
    await accessTable().findByText("Full House");
    expect(within(card("Registrations")).queryByText("—")).not.toBeInTheDocument();
  });

  it("shows counted zeros as 0", async () => {
    vi.mocked(api.get).mockImplementation((url) =>
      url === "/organization/audience-summary"
        ? Promise.resolve({ data: { ...SUMMARY, registrations: 0, at_capacity: 0,
                                    registration_required: 0, events: 0, events_with_capacity: 0 } })
        : url === "/events"
          ? Promise.resolve({ data: { items: [], total: 0 } })
          : Promise.resolve({ data: ATTENDANCE }));
    renderPage();

    // A real zero is a figure. It must not be rendered as "unavailable".
    await waitFor(() => expect(within(card("Registrations")).getByText("0")).toBeInTheDocument());
    expect(within(card("Registrations")).queryByText("—")).not.toBeInTheDocument();
  });

  it("shows an em dash — never a zero — when the summary call fails", async () => {
    failSummary = true;
    renderPage();
    await accessTable().findByText("Full House");

    expect(await screen.findByText(/couldn't load the audience totals/i)).toBeInTheDocument();
    expect(within(card("Registrations")).getByText("—")).toBeInTheDocument();
    expect(within(card("Registrations")).queryByText("0")).not.toBeInTheDocument();
  });

  it("keeps the table working when only the summary failed", async () => {
    failSummary = true;
    renderPage();
    expect(await accessTable().findByText("Full House")).toBeInTheDocument();
  });

  it("explains an at-capacity zero when nothing has a capacity", async () => {
    vi.mocked(api.get).mockImplementation((url) =>
      url === "/organization/audience-summary"
        ? Promise.resolve({ data: { ...SUMMARY, at_capacity: 0, events_with_capacity: 0 } })
        : url === "/events"
          ? Promise.resolve({ data: { items: EVENTS, total: 3 } })
          : Promise.resolve({ data: ATTENDANCE }));
    renderPage();
    // 0 of 0 capped events reads differently from 0 of 12.
    expect(await screen.findByText(/no event has a capacity set/i)).toBeInTheDocument();
  });
});

// ── the table ──────────────────────────────────────────────────────────────────────────

describe("per-event figures", () => {
  it("shows the real registered count for each event", async () => {
    renderPage();
    await accessTable().findByText("Full House");

    // The Registered cell is split across elements ("10" + " / 10"), so getByText cannot see
    // it as one string — assert on the row's text instead.
    expect(rowFor("Full House").textContent).toContain("10");
    expect(within(rowFor("Nearly There")).getByText(/^9$/)).toBeInTheDocument();
    expect(within(rowFor("Open Door")).getByText(/^0$/)).toBeInTheDocument();
  });

  it("renders a counted zero as 0, not an em dash", async () => {
    renderPage();
    await accessTable().findByText("Open Door");
    const row = rowFor("Open Door");
    expect(within(row).getByText("0")).toBeInTheDocument();
  });

  it("renders an em dash only when the response omits the count", async () => {
    // An older API build that does not send registered_count at all.
    vi.mocked(api.get).mockImplementation((url) =>
      url === "/events"
        ? Promise.resolve({ data: { items: [{ ...EVENTS[0], registered_count: undefined }], total: 1 } })
        : url === "/organization/audience-summary"
          ? Promise.resolve({ data: SUMMARY })
          : Promise.resolve({ data: ATTENDANCE }));
    renderPage();
    await accessTable().findByText("Full House");
    const headers = accessTable().getAllByRole("columnheader").map((th) => th.textContent.trim());
    const cell = within(rowFor("Full House")).getAllByRole("cell")[headers.indexOf("Registrations")];
    expect(within(cell).getByText("—")).toBeInTheDocument();
    expect(within(cell).queryByText("0")).not.toBeInTheDocument();
  });

  it("names the real capacity, and says Uncapped only when none is configured", async () => {
    renderPage();
    await accessTable().findByText("Full House");

    expect(within(rowFor("Full House")).getByText(/of 10/)).toBeInTheDocument();
    // registration_limit is null on this one — genuinely uncapped.
    expect(within(rowFor("Open Door")).getByText(/uncapped/i)).toBeInTheDocument();
    expect(within(rowFor("Nearly There")).queryByText(/uncapped/i)).not.toBeInTheDocument();
  });

  it("takes the audience type from the event's own visibility", async () => {
    renderPage();
    await accessTable().findByText("Full House");
    expect(within(rowFor("Full House")).getByText(/public/i)).toBeInTheDocument();
    // Not hardcoded to Public — this one really is private.
    expect(within(rowFor("Nearly There")).getByText(/private/i)).toBeInTheDocument();
  });

  it("shows the real registration state per event", async () => {
    renderPage();
    await accessTable().findByText("Full House");
    expect(within(rowFor("Full House")).getByText(/required/i)).toBeInTheDocument();
    // Exact match: the event is literally called "Open Door", so a loose /open/i matches the
    // title cell too.
    expect(within(rowFor("Open Door")).getByText("Open")).toBeInTheDocument();
  });
});

// ── range, search, pagination ──────────────────────────────────────────────────────────

describe("the date range is real", () => {
  it("sends the SAME range key to the summary and the events list", async () => {
    renderPage();
    await accessTable().findByText("Full House");
    expect(summaryParams().range).toBe("30d");
    expect(listParams().range).toBe("30d");
  });

  it.each(["7 days", "90 days"])("refetches everything when %s is chosen", async (label) => {
    const u = userEvent.setup();
    renderPage();
    await accessTable().findByText("Full House");

    await u.click(screen.getByRole("button", { name: label }));

    const key = label === "7 days" ? "7d" : "90d";
    await waitFor(() => expect(summaryParams().range).toBe(key));
    // The table window moves with it — the buttons are not decoration over a fixed list.
    await waitFor(() => expect(listParams().range).toBe(key));
  });

  // Bug report #7: the table used to send a browser-computed `date_from` and nothing else,
  // so the window had no end and every future-scheduled event stayed in "Last 30 days" (and in
  // audience-access.csv, which is built from the same rows). The window is now decided by the
  // server from the range key, ending now, exactly as the KPI row, attendance and insights are.
  it("never sends an open-ended date_from window to the events list", async () => {
    const u = userEvent.setup();
    renderPage();
    await accessTable().findByText("Full House");
    expect(listParams().date_from).toBeUndefined();
    expect(listParams().date_to).toBeUndefined();

    await u.click(screen.getByRole("button", { name: "90 days" }));
    await waitFor(() => expect(listParams().range).toBe("90d"));
    expect(listParams().date_from).toBeUndefined();
  });

  it("asks for the summary, attendance, insights and table over one window", async () => {
    const u = userEvent.setup();
    renderPage();
    await accessTable().findByText("Full House");
    await u.click(screen.getByRole("button", { name: "7 days" }));
    await waitFor(() => expect(listParams().range).toBe("7d"));
    await waitFor(() => expect(insightsParams().range).toBe("7d"));
    expect(summaryParams().range).toBe("7d");
    const attendance = vi.mocked(api.get).mock.calls.filter(([u]) => u === "/organization/audience-attendance");
    expect(attendance[attendance.length - 1][1].params.range).toBe("7d");
  });
});

describe("search is server-side", () => {
  it("sends q to the API rather than filtering the fetched page", async () => {
    const u = userEvent.setup();
    renderPage();
    await accessTable().findByText("Full House");

    await u.type(screen.getByLabelText(/search events/i), "Nearly");
    await waitFor(() => expect(listParams().q).toBe("Nearly"));
  });

  it("returns to page 1 when a search narrows the set", async () => {
    const u = userEvent.setup();
    eventsTotal = 120;
    renderPage();
    await accessTable().findByText("Full House");

    await u.click(screen.getByRole("button", { name: "2" }));
    await waitFor(() => expect(listParams().page).toBe(2));

    await u.type(screen.getByLabelText(/search events/i), "Nearly");
    await waitFor(() => expect(listParams().q).toBe("Nearly"));
    expect(listParams().page).toBe(1);
  });
});

describe("pagination is server-side", () => {
  it("asks for a page and a page size inside the API cap", async () => {
    renderPage();
    await accessTable().findByText("Full House");
    expect(listParams().page).toBe(1);
    expect(listParams().page_size).toBeLessThanOrEqual(100);
  });

  it("reports the dataset total and reaches later pages", async () => {
    const u = userEvent.setup();
    eventsTotal = 120;
    renderPage();
    await accessTable().findByText("Full House");

    expect(await screen.findByText(/of 120/)).toBeInTheDocument();
    await u.click(screen.getByRole("button", { name: "2" }));
    await waitFor(() => expect(listParams().page).toBe(2));
  });
});

// ── export, scoping, and the removed link ──────────────────────────────────────────────

describe("export", () => {
  it("exports the counted values, not placeholders", async () => {
    const u = userEvent.setup();
    renderPage();
    await accessTable().findByText("Full House");

    await u.click(screen.getByRole("button", { name: /export/i }));
    expect(downloadCsv).toHaveBeenCalled();

    const [, rows, cols] = downloadCsv.mock.calls[0];
    const registered = cols.find(([h]) => h === "Registered")[1];
    const capacity = cols.find(([h]) => h === "Capacity")[1];
    const full = rows.find((r) => r.title === "Full House");
    const open = rows.find((r) => r.title === "Open Door");

    expect(registered(full)).toBe(10);
    expect(registered(open)).toBe(0);          // a counted zero, exported as 0
    expect(capacity(full)).toBe(10);
    // Genuinely uncapped: no number is invented, and the cell says so rather than sitting blank
    // (bug report #8 — an empty cell was ambiguous in a spreadsheet).
    expect(capacity(open)).toBe("Unlimited");
  });
});

describe("organization scoping", () => {
  it("never sends an org_id — the server derives it from the session", async () => {
    renderPage();
    await accessTable().findByText("Full House");
    for (const [, cfg] of vi.mocked(api.get).mock.calls) {
      expect(cfg?.params ?? {}).not.toHaveProperty("org_id");
    }
  });
});

describe("the Playback & Access entry points are gone", () => {
  it("no longer offers a Playback gates action", async () => {
    renderPage();
    await accessTable().findByText("Full House");
    expect(screen.queryByText(/playback gates/i)).not.toBeInTheDocument();
  });

  it("links nowhere into /organization/playback", async () => {
    const { container } = renderPage();
    await accessTable().findByText("Full House");
    const hrefs = [...container.querySelectorAll("a")].map((a) => a.getAttribute("href"));
    expect(hrefs.some((h) => h && h.includes("/organization/playback"))).toBe(false);
  });
});

// ── audience insights ─────────────────────────────────────────────────────────────────────

describe("audience insights", () => {
  it("lists viewers by country with their share, and says how many gave none", async () => {
    renderPage();
    const geo = await screen.findByRole("list", { name: "Viewers by country" });
    expect(within(geo).getByText("India")).toBeInTheDocument();
    expect(within(geo).getByText("4 viewers · 50%")).toBeInTheDocument();
    expect(within(geo).getByText("United States")).toBeInTheDocument();
    expect(within(block("Audience geography")).getByText("2 viewers did not share a country.")).toBeInTheDocument();
  });

  it("folds countries past the top five into one Other row", async () => {
    const many = ["AA", "BB", "CC", "DD", "EE", "FF", "GG"].map((code, i) => ({
      country_code: code, country_name: `Country ${code}`, viewers: 7 - i, percentage: 10,
    }));
    insights = { ...INSIGHTS, geography: many, geography_known: 28, geography_unknown: 0 };
    renderPage();
    const geo = await screen.findByRole("list", { name: "Viewers by country" });
    expect(within(geo).getAllByRole("listitem")).toHaveLength(6);
    // FF (2) + GG (1) = 3 of 28 known.
    expect(within(geo).getByText("Other countries (2)")).toBeInTheDocument();
    expect(within(geo).getByText("3 viewers · 11%")).toBeInTheDocument();
  });

  it("shows the device mix and the detected browser, OS and player classes", async () => {
    renderPage();
    const devices = await screen.findByRole("list", { name: "Viewers by device" });
    expect(within(devices).getByText("Desktop")).toBeInTheDocument();
    expect(within(devices).getByText("6 viewers · 60%")).toBeInTheDocument();
    expect(within(devices).getByText("Mobile")).toBeInTheDocument();
    const mix = block("Device and player mix");
    expect(within(mix).getByText("Chrome 70% · Safari 30%")).toBeInTheDocument();
    expect(within(mix).getByText("Web browser 100%")).toBeInTheDocument();
  });

  it("totals blocked join attempts with their reasons", async () => {
    renderPage();
    const reasons = await screen.findByRole("list", { name: "Blocked join attempts by reason" });
    expect(within(block("Blocked join attempts")).getByText("3")).toBeInTheDocument();
    expect(within(reasons).getByText("Invalid or expired invitation")).toBeInTheDocument();
    expect(within(reasons).getByText("Registration full")).toBeInTheDocument();
  });

  it("states registration → attendance as counted registrations who attended", async () => {
    renderPage();
    expect(await screen.findByText("2 of 4 registered viewers attended")).toBeInTheDocument();
    expect(within(screen.getByText("Registration → attendance").closest("div")).getByText("50%")).toBeInTheDocument();
  });

  it("says Not applicable, never 0%, when nobody registered in the window", async () => {
    insights = { ...INSIGHTS, registration_attendance: { applicable: false, registered: 0, attended: 0, rate: null } };
    renderPage();
    expect(await screen.findByText("No registrations in this window")).toBeInTheDocument();
    const fact = screen.getByText("Registration → attendance").closest("div");
    expect(within(fact).getByText("Not applicable")).toBeInTheDocument();
    expect(within(fact).queryByText("0%")).not.toBeInTheDocument();
  });

  it("shows a counted 0% when registrants exist and none attended", async () => {
    insights = { ...INSIGHTS, registration_attendance: { applicable: true, registered: 3, attended: 0, rate: 0 } };
    renderPage();
    expect(await screen.findByText("0 of 3 registered viewers attended")).toBeInTheDocument();
  });

  it("shows empty states when nothing has been collected", async () => {
    insights = {
      ...INSIGHTS, viewers: 0, geography: [], geography_known: 0, geography_unknown: 0, device_mix: [],
      device_breakdown: { browsers: [], operating_systems: [], clients: [] },
      blocked_join_attempts: { total: 0, reasons: [] },
    };
    renderPage();
    expect(await screen.findByText("No geography data collected yet")).toBeInTheDocument();
    expect(screen.getByText("No viewer device data yet")).toBeInTheDocument();
    expect(screen.getByText("No blocked join attempts in this window")).toBeInTheDocument();
  });

  it("says it could not load, with a retry, instead of showing zeros", async () => {
    failInsights = true;
    renderPage();
    expect(await screen.findByText("Couldn't load audience insights.")).toBeInTheDocument();
    expect(screen.queryByText("No geography data collected yet")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("follows the page's date range", async () => {
    const u = userEvent.setup();
    renderPage();
    await accessTable().findByText("Full House");
    await waitFor(() => expect(insightsParams().range).toBe("30d"));
    await u.click(screen.getByRole("button", { name: "7 days" }));
    await waitFor(() => expect(insightsParams().range).toBe("7d"));
    expect(insightsParams()).not.toHaveProperty("org_id");
  });

  it("no longer claims these figures are deliberately not measured", async () => {
    renderPage();
    await screen.findByRole("heading", { name: "Audience insights" });
    expect(screen.queryByRole("heading", { name: "Not measured" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Deliberate:/)).not.toBeInTheDocument();
  });
});

describe("error handling", () => {
  it("shows a real error state when the events list fails", async () => {
    vi.mocked(api.get).mockImplementation((url) =>
      url === "/events"
        ? Promise.reject(new Error("500"))
        : Promise.resolve({ data: url.includes("summary") ? SUMMARY : ATTENDANCE }));
    renderPage();
    expect(await screen.findByText(/couldn't load events/i)).toBeInTheDocument();
  });
});

// ── player sessions (ORG-03 "Playback activity" and the table's Sessions column) ─────────────

describe("player sessions", () => {
  const QOE = {
    live: { sessions: 5 }, replay: { sessions: 2 },
    total: { sessions: 7, playback_starts: 6, failed_sessions: 0, failures: [] },
    series: { bucket: "day", timezone: "UTC", points: [
      { start: "2026-10-20T00:00:00+00:00", sessions: 3, playback_starts: 3 },
      { start: "2026-10-21T00:00:00+00:00", sessions: 4, playback_starts: 3 },
    ] },
    by_event: { e1: 4, e2: 3 },
  };
  const withQoe = (qoe) => {
    serve();
    const base = vi.mocked(api.get).getMockImplementation();
    vi.mocked(api.get).mockImplementation((url, cfg) =>
      url === "/organization/playback/qoe" ? Promise.resolve({ data: qoe }) : base(url, cfg));
  };
  const sessionsOf = (title) => {
    const headers = accessTable().getAllByRole("columnheader").map((th) => th.textContent.trim());
    return within(rowFor(title)).getAllByRole("cell")[headers.indexOf("Sessions")];
  };

  it("counts each event's sessions from the server, and a listed event with none as 0", async () => {
    withQoe(QOE);
    renderPage();
    await accessTable().findByText("Full House");
    await waitFor(() => expect(sessionsOf("Full House")).toHaveTextContent("4"));
    expect(sessionsOf("Nearly There")).toHaveTextContent("3");
    expect(sessionsOf("Open Door")).toHaveTextContent("0");
    expect(screen.getByText("7 total sessions")).toBeInTheDocument();
    expect(screen.getByText(/Live 5 · Replay 2/)).toBeInTheDocument();
  });

  it("asks for the page's own window — 90 days is 90 days, not all time", async () => {
    withQoe(QOE);
    renderPage();
    await accessTable().findByText("Full House");
    await userEvent.click(screen.getByRole("button", { name: "90 days" }));
    await waitFor(() => {
      const windows = vi.mocked(api.get).mock.calls
        .filter(([u]) => u === "/organization/playback/qoe").map(([, c]) => c.params.window);
      expect(windows).toContain("90d");
      expect(windows).not.toContain("all");
    });
  });

  it("says nothing was reported instead of drawing an empty chart", async () => {
    withQoe({ ...QOE, total: { sessions: 0 }, live: { sessions: 0 }, replay: { sessions: 0 },
              series: { bucket: "day", timezone: "UTC", points: [] }, by_event: {} });
    renderPage();
    expect(await screen.findByText("No playback sessions were reported in this window.")).toBeInTheDocument();
  });

  it("shows — for every event's sessions when the player figures cannot be read", async () => {
    serve();
    const base = vi.mocked(api.get).getMockImplementation();
    vi.mocked(api.get).mockImplementation((url, cfg) =>
      url === "/organization/playback/qoe" ? Promise.reject(new Error("down")) : base(url, cfg));
    renderPage();
    await accessTable().findByText("Full House");
    await waitFor(() => expect(sessionsOf("Full House")).toHaveTextContent("—"));
    expect(sessionsOf("Full House")).not.toHaveTextContent("0");
  });
});

// ── sorting ──────────────────────────────────────────────────────────────────────────────

describe("sorting", () => {
  it("keeps every server-side order, including visibility and capacity", async () => {
    const user = userEvent.setup();
    renderPage();
    await accessTable().findByText("Full House");
    const sortBy = screen.getByRole("combobox", { name: "Sort events" });
    await user.selectOptions(sortBy, "visibility:asc");
    await waitFor(() => expect(listParams()).toMatchObject({ sort_by: "visibility", order: "asc" }));
    await user.selectOptions(sortBy, "pct:desc");
    await waitFor(() => expect(listParams()).toMatchObject({ sort_by: "registration_limit", order: "desc" }));
    await user.selectOptions(sortBy, "registered:desc");
    await waitFor(() => expect(listParams()).toMatchObject({ sort_by: "registered", order: "desc" }));
    await user.selectOptions(sortBy, "start_time:desc");
    await waitFor(() => expect(listParams()).toMatchObject({ sort_by: "start_time", order: "desc" }));
  });
});


// ── metrics clarity and independence (Phase 3 regression tests) ───────────────────

describe("metrics clarity and independence (registrations vs playback sessions)", () => {
  const withMetrics = ({ registrations, qoeTotal, qoeByEvent = {}, failQoe = false }) => {
    serve();
    const base = vi.mocked(api.get).getMockImplementation();
    vi.mocked(api.get).mockImplementation((url, cfg) => {
      if (url === "/organization/audience-summary") {
        return Promise.resolve({
          data: { ...SUMMARY, registrations, range: cfg?.params?.range || "30d" },
        });
      }
      if (url === "/organization/playback/qoe") {
        if (failQoe) return Promise.reject(new Error("qoe failed"));
        return Promise.resolve({
          data: {
            window: cfg?.params?.window || "30d",
            live: { sessions: Math.floor(qoeTotal * 0.7) },
            replay: { sessions: Math.ceil(qoeTotal * 0.3) },
            total: {
              sessions: qoeTotal,
              playback_starts: qoeTotal,
              failed_sessions: 0,
              failures: [],
            },
            series: {
              bucket: "day",
              timezone: "UTC",
              points: qoeTotal > 0 ? [{ start: "2026-10-20T00:00:00+00:00", sessions: qoeTotal, playback_starts: qoeTotal }] : [],
            },
            by_event: qoeByEvent,
          },
        });
      }
      return base(url, cfg);
    });
  };

  it("scenario 1: registrations exist but playback sessions do not", async () => {
    withMetrics({ registrations: 7, qoeTotal: 0, qoeByEvent: {} });
    renderPage();
    await accessTable().findByText("Full House");

    // Registrations KPI is present and non-zero
    expect(within(card("Registrations")).queryByText("—")).not.toBeInTheDocument();
    expect(screen.getByText(/Across events in window · does not imply attendance/i)).toBeInTheDocument();

    // Playback sessions is 0
    await waitFor(() => expect(screen.getByText("0 total sessions")).toBeInTheDocument());
    expect(screen.getByText("No playback sessions were reported in this window.")).toBeInTheDocument();
    expect(
      screen.getByText(/Player telemetry is recorded only when viewers start video playback/i)
    ).toBeInTheDocument();
  });

  it("scenario 2: registrations and playback sessions both exist", async () => {
    withMetrics({ registrations: 19, qoeTotal: 12, qoeByEvent: { e1: 8, e2: 4 } });
    renderPage();
    await accessTable().findByText("Full House");

    expect(within(card("Registrations")).queryByText("—")).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByText("12 total sessions")).toBeInTheDocument());
    expect(screen.queryByText("No playback sessions were reported in this window.")).not.toBeInTheDocument();
  });

  it("scenario 3: playback sessions exist but registrations do not", async () => {
    withMetrics({ registrations: 0, qoeTotal: 15, qoeByEvent: { e1: 15 } });
    renderPage();
    await accessTable().findByText("Full House");

    await waitFor(() => expect(within(card("Registrations")).getByText("0")).toBeInTheDocument());
    expect(screen.getByText("15 total sessions")).toBeInTheDocument();
  });

  it("scenario 4 & 5: switching between 7-day, 30-day, and 90-day updates both metrics and date wording", async () => {
    const u = userEvent.setup();
    withMetrics({ registrations: 7, qoeTotal: 3, qoeByEvent: { e1: 3 } });
    renderPage();
    await accessTable().findByText("Full House");

    // Initially 30 days
    expect(screen.getByText(/Events in the selected 30 days/i)).toBeInTheDocument();
    expect(screen.getByText(/Reported in the last 30 days · not unique people/i)).toBeInTheDocument();
    expect(screen.getByText(/Playback sessions reported in the last 30 days/i)).toBeInTheDocument();

    // Switch to 7 days
    await u.click(screen.getByRole("button", { name: "7 days" }));
    await waitFor(() => {
      const qoeCalls = vi.mocked(api.get).mock.calls.filter(([u]) => u === "/organization/playback/qoe");
      expect(qoeCalls[qoeCalls.length - 1][1].params.window).toBe("7d");
    });
    expect(screen.getByText(/Events in the selected 7 days/i)).toBeInTheDocument();
    expect(screen.getByText(/Reported in the last 7 days · not unique people/i)).toBeInTheDocument();

    // Switch to 90 days
    await u.click(screen.getByRole("button", { name: "90 days" }));
    await waitFor(() => {
      const qoeCalls = vi.mocked(api.get).mock.calls.filter(([u]) => u === "/organization/playback/qoe");
      expect(qoeCalls[qoeCalls.length - 1][1].params.window).toBe("90d");
    });
    expect(screen.getByText(/Events in the selected 90 days/i)).toBeInTheDocument();
    expect(screen.getByText(/Reported in the last 90 days · not unique people/i)).toBeInTheDocument();
  });

  it("scenario 8: unavailable QoE displays telemetry unavailable caption and error note", async () => {
    withMetrics({ registrations: 5, qoeTotal: 0, failQoe: true });
    renderPage();
    await accessTable().findByText("Full House");

    await waitFor(() => expect(screen.getByText("Playback telemetry unavailable")).toBeInTheDocument());
    expect(screen.getByText("Playback telemetry couldn't be read.")).toBeInTheDocument();
  });

  it("scenario 9: empty playback state remains visible with 0 total sessions", async () => {
    withMetrics({ registrations: 10, qoeTotal: 0, qoeByEvent: {} });
    renderPage();
    await accessTable().findByText("Full House");

    expect(await screen.findByText("No playback sessions were reported in this window.")).toBeInTheDocument();
    expect(screen.getByText("0 total sessions")).toBeInTheDocument();
  });
});
