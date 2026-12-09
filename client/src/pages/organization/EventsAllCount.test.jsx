// Organization › Events › All events: the card, the All tab and the list agree (bug #14).
//
// ── THE BUG ─────────────────────────────────────────────────────────────────────────────
// The "All events" card read 05 ("Including drafts and completed") over a list reading
// "Showing 1–3 of 3 events", with nothing saying why two were missing.
//
// None were missing. The card summed EVERY key of status-counts' `display_counts` except
// `archived`. That dict also carries `upcoming`, a derived aggregate of statuses already counted
// under their own names, so each upcoming event was counted twice: 3 events, 2 upcoming, 5.
//
// ── THE CONTRACT ────────────────────────────────────────────────────────────────────────
// status-counts sends `total`: what GET /events lists with no filter. The card and the All tab
// show it. A narrowed list (status, search, date) says it is narrowed, by what, and how many
// events All holds, with a way back. Paging never changes the total.
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../api", () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  errMsg: (e) => e?.message ?? "Something went wrong.",
  API_BASE: "http://api.test",
  AUTH_EXPIRED_EVENT: "zoiko:auth-expired",
}));
vi.mock("../../ui/Toast", () => ({ notify: { error: vi.fn(), success: vi.fn(), alert: vi.fn() } }));
vi.mock("../../auth/AuthContext", () => ({
  useAuth: () => ({ user: { id: "u1", full_name: "Ada", email: "ada@example.com", role: "org_admin" }, logout: vi.fn() }),
}));
vi.mock("../../ui/Counter", () => ({ default: ({ value }) => <>{value}</> }));
vi.mock("../../components/organization/RecordingPanel", () => ({ default: () => null }));
vi.mock("../../components/organization/EventCommercial", () => ({ default: () => null }));

import api from "../../api";
import { displayStatusOf } from "../../data/events";
import { ThemeProvider } from "../../theme/ThemeContext";
import Events from "./Events";

const DAY = 86400_000;
const at = (days) => new Date(Date.now() + days * DAY).toISOString();
const row = (id, status, startDays, extra = {}) => ({
  id, title: `Event ${id}`, slug: id, status, start_time: at(startDays), end_time: null,
  visibility: "public", registration_required: false, duration_minutes: 60,
  public_watch_url: `https://example.test/${id}`, display_status: status, start_overdue: false,
  ...extra,
});
const UPCOMING = ["published", "scheduled", "ready_to_arm", "armed"];
const ZERO = { draft: 0, published: 0, scheduled: 0, ready_to_arm: 0, armed: 0, live: 0,
               degraded: 0, ended: 0, cancelled: 0, archived: 0 };

/** The status-counts body the real endpoint returns for `events`, minus what `omit` names. */
function countsFor(events, { omit = [] } = {}) {
  const counts = { ...ZERO };
  for (const e of events) counts[e.status] += 1;
  const display = { ...counts, missed: 0,
                    upcoming: events.filter((e) => UPCOMING.includes(e.status)).length };
  const body = { counts, display_counts: display,
                 total: events.filter((e) => e.status !== "archived").length,
                 attention: { blocked: 0, conditional: 0, events: [] } };
  for (const k of omit) delete body[k];
  return body;
}

let events;
let countsBody;
const listCalls = () => vi.mocked(api.get).mock.calls.filter(([url]) => url === "/events");

function serve() {
  vi.mocked(api.get).mockImplementation((url, cfg) => {
    if (url === "/events/status-counts") return Promise.resolve({ data: countsBody });
    if (url === "/events") {
      const p = cfg?.params || {};
      let items = events.filter((e) => (p.display_status === undefined
        ? e.status !== "archived"
        : p.display_status === "upcoming" ? UPCOMING.includes(e.status)
          : displayStatusOf(e) === p.display_status));
      if (p.q) items = items.filter((e) => e.title.toLowerCase().includes(p.q.toLowerCase()));
      if (p.date_from) items = items.filter((e) => e.start_time >= p.date_from);
      if (p.date_to) items = items.filter((e) => e.start_time <= p.date_to);
      const size = p.page_size || 10;
      const page = p.page || 1;
      return Promise.resolve({ data: { items: items.slice((page - 1) * size, page * size),
                                       total: items.length, page, page_size: size } });
    }
    return Promise.resolve({ data: [] });
  });
}

// The reported organization: three events, two of them upcoming.
const REPORTED = () => [
  row("launch", "scheduled", 19, { title: "Q4 product launch" }),
  row("webinar", "published", 25, { title: "Year-end webinar" }),
  row("townhall", "ended", -20, { title: "November town hall" }),
];

beforeEach(() => {
  vi.clearAllMocks();
  events = REPORTED();
  countsBody = countsFor(events);
  serve();
});

const renderEvents = (path = "/organization/events") => render(
  <ThemeProvider><MemoryRouter initialEntries={[path]}><Events /></MemoryRouter></ThemeProvider>,
);
const table = () => within(screen.queryByRole("table") || document.createElement("div"));
// The tile pads a single digit for display ("03") and keeps the real number in an sr-only
// span; a two-digit value is rendered as-is. Read the number either way.
const kpiAll = () => {
  const tile = screen.getByRole("group", { name: "All events" });
  const real = tile.querySelector(".sr-only");
  return (real || tile.querySelectorAll("p")[1]).textContent;
};
const allTab = () => screen.getByRole("tab", { name: /^All/ });
const summary = () => screen.getByText(/^Showing \d/).textContent.replace(/\s+/g, " ");
const notice = () => screen.queryByTestId("events-filter-notice");

describe("the reported case: three events, two upcoming", () => {
  it("the card reads 3, not 5, and agrees with the list", async () => {
    renderEvents();
    await table().findByText("November town hall");
    await waitFor(() => expect(kpiAll()).toBe("3"));
    expect(allTab()).toHaveTextContent(/^All3$/);
    expect(summary()).toBe("Showing 1–3 of 3 events");
    expect(table().getAllByRole("row")).toHaveLength(4);   // header + 3
  });

  it("the unfiltered list carries no filter notice: nothing is hidden", async () => {
    renderEvents();
    await table().findByText("November town hall");
    expect(notice()).not.toBeInTheDocument();
  });

  it("an older API without `total` still counts each event once", async () => {
    countsBody = countsFor(events, { omit: ["total"] });
    renderEvents();
    await table().findByText("November town hall");
    await waitFor(() => expect(kpiAll()).toBe("3"));
    expect(allTab()).toHaveTextContent(/^All3$/);
  });

  it("an API with canonical counts only still counts 3", async () => {
    countsBody = countsFor(events, { omit: ["total", "display_counts"] });
    renderEvents();
    await table().findByText("November town hall");
    await waitFor(() => expect(kpiAll()).toBe("3"));
  });

  it("the card says archived events are not included", async () => {
    renderEvents();
    await table().findByText("November town hall");
    expect(screen.getByText("Including drafts and completed, not archived")).toBeInTheDocument();
  });
});

describe("a narrowed list says why it is shorter", () => {
  it("a status tab: names it, counts the matches, and keeps the card's total", async () => {
    renderEvents();
    await table().findByText("November town hall");
    await userEvent.click(screen.getByRole("tab", { name: /^Upcoming/ }));
    await waitFor(() => expect(notice()).toHaveTextContent(
      "2 matching events · Filtered by Status: Upcoming · 3 in All events"));
    expect(table().queryByText("November town hall")).not.toBeInTheDocument();
    expect(kpiAll()).toBe("3");
  });

  it("Clear filters brings every event back", async () => {
    renderEvents("/organization/events?status=upcoming");
    await waitFor(() => expect(notice()).toBeInTheDocument());
    await userEvent.click(within(notice()).getByRole("button", { name: "Clear filters" }));
    await table().findByText("November town hall");
    expect(notice()).not.toBeInTheDocument();
    expect(allTab()).toHaveAttribute("aria-selected", "true");
    expect(listCalls().at(-1)[1].params.display_status).toBeUndefined();
  });

  it("a search names the search", async () => {
    renderEvents();
    await table().findByText("November town hall");
    await userEvent.type(screen.getByRole("searchbox"), "town");
    await waitFor(() => expect(notice()).toHaveTextContent(
      "1 matching event · Filtered by Search: “town” · 3 in All events"));
  });

  it("a date range names the range", async () => {
    renderEvents("/organization/events?range=next7");
    await waitFor(() => expect(notice()).toHaveTextContent("Filtered by Date: Next 7 days"));
    expect(notice()).toHaveTextContent("0 matching events");
  });

  it("archived events are reachable, and named as the filter that shows them", async () => {
    events = [...REPORTED(), row("old", "archived", -90, { title: "Archived summit" })];
    countsBody = countsFor(events);
    renderEvents("/organization/events?status=archived");
    await table().findByText("Archived summit");
    expect(notice()).toHaveTextContent(
      "1 matching event · Filtered by Status: Archived · 3 in All events");
    expect(kpiAll()).toBe("3");                       // archived is not in All
  });
});

describe("pagination: the total is every match, the page is a slice", () => {
  beforeEach(() => {
    events = Array.from({ length: 25 }, (_, i) =>
      row(`e${String(i).padStart(2, "0")}`, i % 2 ? "scheduled" : "ended", i % 2 ? 5 + i : -5 - i));
    events.push(row("arch", "archived", -100));
    countsBody = countsFor(events);
  });

  it("page 1 shows 10 rows of 25, and the card and tab say 25", async () => {
    renderEvents();
    await waitFor(() => expect(summary()).toBe("Showing 1–10 of 25 events"));
    expect(table().getAllByRole("row")).toHaveLength(11);
    expect(kpiAll()).toBe("25");
    expect(allTab()).toHaveTextContent(/^All25$/);
    expect(notice()).not.toBeInTheDocument();          // paging is not filtering
  });

  it("the last page is a short slice of the same total", async () => {
    renderEvents();
    await waitFor(() => expect(summary()).toBe("Showing 1–10 of 25 events"));
    await userEvent.click(within(screen.getByRole("navigation", { name: "Pagination" }))
      .getByRole("button", { name: "3" }));
    await waitFor(() => expect(summary()).toBe("Showing 21–25 of 25 events"));
    expect(table().getAllByRole("row")).toHaveLength(6);
    expect(kpiAll()).toBe("25");
  });
});
