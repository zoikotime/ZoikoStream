// Bug report #16: "Time labels on the mobile calendar view get cut off or truncated on screen."
// Expected: "Time labels on the mobile calendar view should display completely without text
// truncation or clipping."
//
// The Calendar view is a seven-day grid that needs 720px. On a phone it scrolled sideways: days
// past the screen edge, time labels cut at it, and every title down to a letter. Phones (below
// 768px) now get the same month as a day-by-day agenda; tablets and desktops keep the grid.
// Measured in a real browser at 320–1280px separately; these tests pin the behaviour.
//
// The viewport is simulated: window.matchMedia answers min-/max-width queries against `width`,
// as a browser does, and resize() tells subscribers the way a real resize does. The page's
// 15 s refresh is fired by hand (as in EventsCalendarDots.test.jsx), so bug #21 is held here too.
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ timers: new Set() }));

vi.mock("../../hooks/useInterval", async () => {
  const { useEffect, useRef } = await import("react");
  return {
    default: function useInterval(callback, delay, enabled = true) {
      const cb = useRef(callback);
      useEffect(() => {
        cb.current = callback;
      });
      useEffect(() => {
        if (!enabled || delay == null) return undefined;
        const fire = () => cb.current();
        h.timers.add(fire);
        return () => h.timers.delete(fire);
      }, [delay, enabled]);
    },
  };
});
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

import api from "../../api";
import { ThemeProvider } from "../../theme/ThemeContext";
import Events from "./Events";

// ── the viewport ─────────────────────────────────────────────────────────────────────────────
let width;
let lists;
const originalMatchMedia = window.matchMedia;
function matches(query) {
  const parts = [...query.matchAll(/\((max|min)-width:\s*([\d.]+)px\)/g)];
  return parts.length > 0 && parts.every(([, kind, n]) => (kind === "max" ? width <= Number(n) : width >= Number(n)));
}
function installViewport(w) {
  width = w;
  lists = new Set();
  window.matchMedia = (query) => {
    const listeners = new Set();
    const mql = {
      media: query,
      get matches() { return matches(query); },
      addEventListener: (_type, fn) => { listeners.add(fn); lists.add(listeners); },
      removeEventListener: (_type, fn) => listeners.delete(fn),
      addListener: (fn) => { listeners.add(fn); lists.add(listeners); },
      removeListener: (fn) => listeners.delete(fn),
    };
    return mql;
  };
}
const resize = (w) => act(() => {
  width = w;
  for (const listeners of lists) for (const fn of [...listeners]) fn();
});

// ── the server ───────────────────────────────────────────────────────────────────────────────
const at = (day, time = "06:00", month = 12, year = 2026) =>
  `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}T${time}:00Z`;
const ev = (id, start, status = "scheduled", { title = `Event ${id}`, minutes = 60 } = {}) => ({
  id, title, slug: id, status, display_status: status,
  start_time: start, end_time: start ? new Date(new Date(start).getTime() + minutes * 60000).toISOString() : null,
  visibility: "public", registration_required: false, duration_minutes: minutes,
});
let server;
let failWindowed;
let holdWindowed; // when set, windowed reads wait on it
const inWindow = (e, p) =>
  (!p.date_from || (e.start_time && new Date(e.start_time) >= new Date(p.date_from))) &&
  (!p.date_to || (e.start_time && new Date(e.start_time) <= new Date(p.date_to)));
let alsoReturn = []; // rows a server might send back whatever the window (e.g. no start time)

beforeEach(() => {
  vi.clearAllMocks();
  h.timers.clear();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-10T06:00:00Z"));
  installViewport(375);
  server = [ev("a", at(12))];
  alsoReturn = [];
  failWindowed = false;
  holdWindowed = null;
  vi.mocked(api.get).mockImplementation(async (url, cfg) => {
    const p = cfg?.params || {};
    if (url === "/events/status-counts") return { data: { counts: {} } };
    if (url === "/events" && p.date_from) {
      if (holdWindowed) await holdWindowed;
      if (failWindowed) throw new Error("Network Error");
      const items = [...server.filter((e) => inWindow(e, p)), ...alsoReturn];
      return { data: { items, total: items.length } };
    }
    if (url === "/events") return { data: { items: [...server], total: server.length, page: 1, page_size: 10 } };
    return { data: {} };
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  window.matchMedia = originalMatchMedia;
});

function renderCalendar(month = "2026-12") {
  return render(
    <ThemeProvider>
      <MemoryRouter initialEntries={[`/organization/events?view=calendar&month=${month}`]}>
        <Routes>
          <Route path="/organization/events" element={<Events />} />
          <Route path="/organization/events/:id" element={<h1>workspace</h1>} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>
  );
}

const refresh = () => act(async () => { for (const fire of h.timers) fire(); });
const agenda = (label = "December 2026") => screen.queryByRole("list", { name: `Events by day, ${label}` });
const grid = () => screen.queryByText("Mon");
// A day in the agenda: its heading, and the entries listed under it.
const dayRow = (heading) => within(agenda()).getByRole("heading", { name: new RegExp(`^${heading}`) }).closest("li");
// An entry's name is "time, title, status[, Overlaps another event]".
const entry = (where, id) => within(where).queryByRole("button", { name: new RegExp(`,\\s*Event ${id}\\s*,`) });
const localTime = (iso) => new Date(iso).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
const agendaReady = async () => waitFor(() => expect(agenda()).not.toBeNull());

describe("bug #16: phones get a day-by-day agenda; tablets and desktops keep the grid", () => {
  it.each([320, 360, 375, 390, 414])("shows the month as an agenda at %ipx, with no seven-day grid", async (w) => {
    installViewport(w);
    renderCalendar();
    await agendaReady();
    expect(grid()).toBeNull();
    expect(entry(dayRow("Saturday, December 12"), "a")).not.toBeNull();
  });

  it.each([768, 1024, 1280])("keeps the seven-day grid at %ipx", async (w) => {
    installViewport(w);
    renderCalendar();
    await screen.findByText("Mon");
    for (const d of ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]) expect(screen.getByText(d)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText("Saturday, December 12").parentElement).toHaveTextContent("Event a"));
    expect(agenda()).toBeNull();
  });

  it("switches layout when the window crosses 768px, keeping the month and not re-reading it", async () => {
    renderCalendar();
    await agendaReady();
    const reads = () => vi.mocked(api.get).mock.calls.filter(([u, c]) => u === "/events" && c?.params?.date_from).length;
    const before = reads();

    await resize(1024);
    expect(agenda()).toBeNull();
    expect(screen.getByText("Mon")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "December 2026" })).toBeInTheDocument();

    await resize(767);
    expect(agenda()).not.toBeNull();
    expect(grid()).toBeNull();
    expect(reads()).toBe(before);
  });

  it("shows each entry's whole time and whole title, however long the title", async () => {
    const title = "Q4 product launch — global keynote, partner announcements and the full live Q&A with the leadership team";
    server = [ev("q", at(24, "05:00"), "scheduled", { title })];
    renderCalendar();
    await agendaReady();

    const button = within(dayRow("Thursday, December 24")).getByRole("button");
    expect(within(button).getByText(localTime(at(24, "05:00")))).toBeInTheDocument();
    const shown = within(button).getByText(title);
    expect(shown).not.toHaveClass("truncate");
    expect(shown).toHaveClass("break-words");
    expect(button).not.toHaveClass("truncate");
  });

  it("lists every event of a busy day, earliest first, with none folded into '+N more'", async () => {
    server = [
      ev("late", at(24, "12:30")), ev("early", at(24, "03:00")),
      ev("mid", at(24, "08:30")), ev("noon", at(24, "06:30")),
    ];
    renderCalendar();
    await agendaReady();

    const names = within(dayRow("Thursday, December 24")).getAllByRole("button").map((b) => b.textContent);
    expect(names.map((t) => t.match(/Event (\w+)/)[1])).toEqual(["early", "noon", "mid", "late"]);
    expect(screen.queryByText(/more$/)).toBeNull();
  });

  it("lists an event once even if the server repeats it", async () => {
    server = [ev("a", at(12)), ev("a", at(12))];
    renderCalendar();
    await agendaReady();
    expect(within(dayRow("Saturday, December 12")).getAllByRole("button")).toHaveLength(1);
  });

  it("folds days with nothing on into one line each, and gives today a line of its own", async () => {
    server = [ev("a", at(12)), ev("b", at(20))];
    renderCalendar();
    await agendaReady();

    const rows = within(agenda()).getAllByRole("listitem").filter((li) => li.parentElement === agenda());
    expect(rows.map((li) => li.textContent)).toEqual([
      "Tue, Dec 1 – Wed, Dec 9 · No events",
      "Thu, Dec 10 · No eventsToday",
      "Fri, Dec 11 · No events",
      expect.stringMatching(/^Saturday, December 12/),
      "Sun, Dec 13 – Sat, Dec 19 · No events",
      expect.stringMatching(/^Sunday, December 20/),
      "Mon, Dec 21 – Thu, Dec 31 · No events",
    ]);
  });

  it("says a month has no events, rather than listing a page of empty days", async () => {
    renderCalendar("2027-02");
    expect(await screen.findByText("No events in February 2027.")).toBeInTheDocument();
    expect(agenda("February 2027")).toBeNull();
  });

  it("leaves an event with no start time off the agenda, as the grid leaves it off a day", async () => {
    alsoReturn = [ev("tbc", null, "draft")];
    renderCalendar();
    await agendaReady();
    expect(entry(agenda(), "tbc")).toBeNull();
    expect(entry(agenda(), "a")).not.toBeNull();

    await resize(1280);
    expect(screen.queryByText("Event tbc")).toBeNull();
  });

  it("shows each event's status and marks overlapping events, as the grid does", async () => {
    server = [ev("a", at(12, "06:00")), ev("b", at(12, "06:30"), "draft"), ev("c", at(20))];
    renderCalendar();
    await agendaReady();

    const day = dayRow("Saturday, December 12");
    expect(entry(day, "a")).toHaveTextContent(/Scheduled.*Overlaps another event/);
    expect(entry(day, "b")).toHaveTextContent(/Draft.*Overlaps another event/);
    expect(entry(agenda(), "c")).not.toHaveTextContent(/Overlaps/);
    expect(screen.getByText(/1 overlapping/)).toBeInTheDocument();
  });

  it("opens an event's workspace from the agenda by click", async () => {
    renderCalendar();
    await agendaReady();
    await userEvent.setup().click(entry(agenda(), "a"));
    expect(await screen.findByRole("heading", { name: "workspace" })).toBeInTheDocument();
  });

  it("opens an event's workspace from the agenda by keyboard", async () => {
    renderCalendar();
    await agendaReady();
    const button = entry(agenda(), "a");
    button.focus();
    expect(button).toHaveFocus();
    await userEvent.setup().keyboard("{Enter}");
    expect(await screen.findByRole("heading", { name: "workspace" })).toBeInTheDocument();
  });

  it("moves between months, and back to this month, from the agenda", async () => {
    server = [ev("a", at(12)), ev("j", at(7, "06:00", 1, 2027))];
    renderCalendar();
    await agendaReady();
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: "Next month" }));
    await waitFor(() => expect(agenda("January 2027")).not.toBeNull());
    expect(entry(agenda("January 2027"), "j")).not.toBeNull();
    expect(entry(agenda("January 2027"), "a")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Next month" }));
    await user.click(screen.getByRole("button", { name: "Today" }));
    await waitFor(() => expect(agenda("December 2026")).not.toBeNull());
    expect(entry(agenda(), "a")).not.toBeNull();
  });

  it("shows no 'No events' while the month is still loading", async () => {
    let release;
    holdWindowed = new Promise((r) => { release = r; });
    renderCalendar();
    await screen.findByText("Loading…");
    expect(screen.queryByText(/No events/)).toBeNull();
    expect(agenda()).toBeNull();

    await act(async () => { release(); });
    await agendaReady();
  });
});

describe("bug #21 still holds in the agenda", () => {
  it("adds an event created elsewhere at the regular refresh", async () => {
    renderCalendar();
    await agendaReady();
    server.push(ev("b", at(20)));
    await refresh();
    await waitFor(() => expect(entry(dayRow("Sunday, December 20"), "b")).not.toBeNull());
  });

  it("moves a rescheduled event to its new day", async () => {
    renderCalendar();
    await agendaReady();
    server = [ev("a", at(22))];
    await refresh();
    await waitFor(() => expect(entry(dayRow("Tuesday, December 22"), "a")).not.toBeNull());
    expect(within(agenda()).queryByRole("heading", { name: /^Saturday, December 12/ })).toBeNull();
  });

  it("removes a deleted event", async () => {
    server = [ev("a", at(12)), ev("b", at(20))];
    renderCalendar();
    await agendaReady();
    server = [ev("b", at(20))];
    await refresh();
    await waitFor(() => expect(entry(agenda(), "a")).toBeNull());
    expect(entry(agenda(), "b")).not.toBeNull();
  });

  it("shows an event that goes on air as Live", async () => {
    renderCalendar();
    await agendaReady();
    expect(entry(agenda(), "a")).toHaveTextContent("Scheduled");
    server = [ev("a", at(12), "live")];
    await refresh();
    await waitFor(() => expect(entry(agenda(), "a")).toHaveTextContent("Live"));
    expect(entry(agenda(), "a").querySelector("span[aria-hidden='true'].rounded-full")).toHaveClass("bg-violet-500");
  });

  it("keeps the agenda on screen, with no Loading flash, while a refresh is in flight", async () => {
    renderCalendar();
    await agendaReady();
    let release;
    holdWindowed = new Promise((r) => { release = r; });
    server.push(ev("b", at(20)));
    await refresh();

    expect(screen.queryByText("Loading…")).toBeNull();
    expect(entry(agenda(), "a")).not.toBeNull();

    holdWindowed = null;
    await act(async () => { release(); });
    await waitFor(() => expect(entry(agenda(), "b")).not.toBeNull());
  });

  it("keeps the agenda when a background refresh fails", async () => {
    renderCalendar();
    await agendaReady();
    failWindowed = true;
    await refresh();
    await act(async () => {});
    expect(screen.queryByText("Couldn't load the calendar")).toBeNull();
    expect(entry(dayRow("Saturday, December 12"), "a")).not.toBeNull();
  });

  it("still offers Retry when the month cannot be read at all, then shows the agenda", async () => {
    failWindowed = true;
    renderCalendar();
    expect(await screen.findByText("Couldn't load the calendar")).toBeInTheDocument();
    failWindowed = false;
    await userEvent.setup().click(screen.getByRole("button", { name: /retry|try again/i }));
    await agendaReady();
    expect(entry(agenda(), "a")).not.toBeNull();
  });
});
