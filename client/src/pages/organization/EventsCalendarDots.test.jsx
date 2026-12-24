// Bug report #21: "Calendar indicator dots persist or fail to update after event changes."
// Expected: "Calendar event indicator dots should dynamically refresh to reflect newly added,
// rescheduled, or deleted events."
//
// Two calendars on Events show event dots: the mini calendar beside the list (one dot per day
// with events, rose when one is live) and the full Calendar view (a status dot per event).
//   * The list refreshes itself every 15 s, but the mini calendar was only re-read after a
//     create or delete made on this page, so an event added, moved or deleted anywhere else
//     (another tab, a teammate) left its dots stale beside a list that already showed the change.
//   * The Calendar view was read once per month: neither that refresh nor this page's own
//     "Create event" reached it, so a new event did not appear until the month was changed.
//
// The 15 s timer is driven by hand: useInterval is replaced by the same ref pattern, minus the
// clock, so `refresh()` runs exactly what one tick of the page's timer runs.
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ timers: new Set(), onCreate: () => {} }));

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
// The page's wiring is under test, not the dialog: "creating" adds the event on the server and
// then does what the real dialog does on success — onCreated(), then close, no navigation.
vi.mock("./CreateEventModal", () => ({
  default: ({ open, onClose, onCreated }) =>
    open ? (
      <button type="button" onClick={() => { h.onCreate(); onCreated?.(); onClose(); }}>
        Finish creating (test)
      </button>
    ) : null,
}));

import api from "../../api";
import { ThemeProvider } from "../../theme/ThemeContext";
import Events from "./Events";

const at = (day, month = 12, year = 2026) =>
  `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}T06:00:00Z`;
const ev = (id, start, status = "scheduled") => ({
  id, title: `Event ${id}`, slug: id, status, display_status: status,
  start_time: start, end_time: start ? new Date(new Date(start).getTime() + 3600000).toISOString() : null,
  visibility: "public", registration_required: false, duration_minutes: 60,
});

// The server: one list of events, read through the same filters the real API applies.
let server;
let failWindowed;
const inWindow = (e, p) =>
  e.start_time &&
  (!p.date_from || new Date(e.start_time) >= new Date(p.date_from)) &&
  (!p.date_to || new Date(e.start_time) <= new Date(p.date_to));

beforeEach(() => {
  vi.clearAllMocks();
  h.timers.clear();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-10T06:00:00Z"));
  server = [ev("a", at(12))];
  failWindowed = false;
  vi.mocked(api.get).mockImplementation((url, cfg) => {
    const p = cfg?.params || {};
    if (url === "/events/status-counts") return Promise.resolve({ data: { counts: {} } });
    if (url === "/events" && p.date_from) {
      if (failWindowed) return Promise.reject(new Error("Network Error"));
      const items = server.filter((e) => inWindow(e, p));
      return Promise.resolve({ data: { items, total: items.length } });
    }
    if (url === "/events") {
      return Promise.resolve({ data: { items: [...server], total: server.length, page: 1, page_size: 10 } });
    }
    return Promise.resolve({ data: {} });
  });
  vi.mocked(api.delete).mockImplementation((url) => {
    const id = url.split("/").pop();
    server = server.filter((e) => e.id !== id);
    return Promise.resolve({ data: {} });
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

function renderEvents(at = "/organization/events") {
  return render(
    <ThemeProvider>
      <MemoryRouter initialEntries={[at]}>
        <Routes>
          <Route path="/organization/events" element={<Events />} />
          <Route path="/organization/events/:id" element={<h1>workspace</h1>} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>
  );
}

// One tick of the page's periodic refresh.
// Async act, so the re-reads it starts settle inside act too.
const refresh = () => act(async () => { for (const fire of h.timers) fire(); });

// ── the mini calendar beside the list ────────────────────────────────────────────────────────
const mini = () => document.querySelector('[aria-label="Events in December 2026"]');
const day = (n) => within(mini()).getByRole("button", { name: new RegExp(`^December ${n}(,|$)`) });
const dotOf = (button) => button.querySelector("span[aria-hidden='true'].rounded-full");
async function miniReady() {
  renderEvents();
  await waitFor(() => expect(day(12)).toHaveAccessibleName("December 12, 1 event, scheduled"));
  expect(dotOf(day(12))).not.toBeNull();
}

describe("bug #21: the mini calendar's dots follow event changes", () => {
  it("shows a dot for an event added elsewhere, at the page's regular refresh", async () => {
    await miniReady();
    expect(dotOf(day(20))).toBeNull();

    server.push(ev("b", at(20)));
    await refresh();

    await waitFor(() => expect(day(20)).toHaveAccessibleName("December 20, 1 event, scheduled"));
    expect(dotOf(day(20))).not.toBeNull();
    expect(dotOf(day(12))).not.toBeNull();
  });

  it("moves a rescheduled event's dot to its new day", async () => {
    await miniReady();

    server = [ev("a", at(22))];
    await refresh();

    await waitFor(() => expect(day(22)).toHaveAccessibleName("December 22, 1 event, scheduled"));
    expect(dotOf(day(22))).not.toBeNull();
    expect(day(12)).toHaveAccessibleName("December 12");
    expect(dotOf(day(12))).toBeNull();
    expect(day(12)).toBeDisabled();
  });

  it("drops the dot when the event is rescheduled into another month", async () => {
    await miniReady();

    server = [ev("a", at(5, 1, 2027))];
    await refresh();

    await waitFor(() => expect(dotOf(day(12))).toBeNull());
    expect(within(mini()).getAllByRole("button").every((b) => dotOf(b) === null)).toBe(true);
  });

  it("removes a deleted event's dot", async () => {
    await miniReady();

    server = [];
    await refresh();

    await waitFor(() => expect(dotOf(day(12))).toBeNull());
    expect(day(12)).toHaveAccessibleName("December 12");
  });

  it("turns the dot to the Live colour when its event goes on air", async () => {
    await miniReady();
    expect(dotOf(day(12))).toHaveClass("bg-violet-500");

    server = [ev("a", at(12), "live")];
    await refresh();

    await waitFor(() => expect(dotOf(day(12))).toHaveClass("bg-rose-500"));
  });

  it("says the month couldn't be read when a refresh fails, instead of silently keeping old dots", async () => {
    await miniReady();

    failWindowed = true;
    await refresh();

    expect(await screen.findByText(/this month.s events couldn.t be read/i)).toBeInTheDocument();
  });

  it("still clears the dot at once when an event is deleted from this page's row menu", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    await miniReady();

    const user = userEvent.setup();
    await user.click(within(screen.getByRole("table")).getByRole("button", { name: "More actions for Event a" }));
    await user.click(await screen.findByRole("menuitem", { name: "Delete event" }));

    await waitFor(() => expect(dotOf(day(12))).toBeNull());
  });

  it("still shows the dot at once for an event created on this page", async () => {
    await miniReady();
    h.onCreate = () => server.push(ev("n", at(18)));

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Create event" }));
    await user.click(screen.getByRole("button", { name: "Finish creating (test)" }));

    await waitFor(() => expect(dotOf(day(18))).not.toBeNull());
  });

  it("does not refresh while the tab is hidden", async () => {
    await miniReady();
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    const before = vi.mocked(api.get).mock.calls.length;

    server.push(ev("b", at(20)));
    await refresh();

    expect(vi.mocked(api.get).mock.calls.length).toBe(before);
    expect(dotOf(day(20))).toBeNull();
    hidden.mockRestore();
  });
});

// Bug report (Dec 23, 2026) #5: an event that had ended still showed the purple "Scheduled" dot.
describe("the mini calendar's dot says what became of the event", () => {
  const legend = () => mini().closest("section").textContent;
  const markOn = (n) => dotOf(day(n))?.dataset.mark;
  const open = async (events) => {
    server = events;
    renderEvents();
    await waitFor(() => expect(dotOf(day(12))).not.toBeNull());
  };

  it("marks an ended event as Ended, not Scheduled, and explains the mark", async () => {
    await open([ev("a", at(12)), ev("b", at(5), "ended")]);
    expect(day(5)).toHaveAccessibleName("December 5, 1 event, ended");
    expect(markOn(5)).toBe("ended");
    expect(dotOf(day(5))).not.toHaveClass("bg-violet-500");
    expect(markOn(12)).toBe("scheduled");
    expect(legend()).toMatch(/Live.*Scheduled.*Ended/);
  });

  it("marks every upcoming status as Scheduled", async () => {
    await open([ev("a", at(12), "ready_to_arm"), ev("b", at(13), "armed"), ev("c", at(14), "published")]);
    for (const n of [12, 13, 14]) expect(markOn(n)).toBe("scheduled");
  });

  it("does not call a cancelled, missed or draft event Scheduled", async () => {
    await open([
      ev("a", at(12), "cancelled"),
      { ...ev("b", at(4)), display_status: "missed" },
      ev("c", at(15), "draft"),
    ]);
    expect(markOn(12)).toBe("off");
    expect(markOn(4)).toBe("off");
    expect(markOn(15)).toBe("draft");
    expect(legend()).toContain("Cancelled or missed");
    expect(legend()).toContain("Draft");
  });

  it("shows the most current event on a day with several, and only needed legend entries", async () => {
    await open([ev("a", at(12), "ended"), ev("b", at(12), "live"), ev("c", at(13), "ended"), ev("d", at(13))]);
    expect(day(12)).toHaveAccessibleName("December 12, 2 events, live");
    expect(markOn(13)).toBe("scheduled");
    expect(legend()).not.toContain("Cancelled or missed");
    expect(legend()).not.toContain("Draft");
  });
});

// ── the full Calendar view ───────────────────────────────────────────────────────────────────
const calendar = (label = "December 2026") => screen.getByRole("region", { name: `Event calendar, ${label}` });
// The cell for a day: the element labelled with that date, and the events listed under it.
const cell = (cal, label) => within(cal).getByLabelText(label).parentElement;
// An entry's name is its time, title and status ("11:30 AM Event a, Scheduled").
const eventIn = (where, id) => within(where).queryByRole("button", { name: new RegExp(`Event ${id}\\s*,`) });

async function calendarReady() {
  renderEvents("/organization/events?view=calendar&month=2026-12");
  await screen.findByRole("region", { name: "Event calendar, December 2026" });
  await waitFor(() => expect(eventIn(cell(calendar(), "Saturday, December 12"), "a")).not.toBeNull());
}

describe("bug #21: the Calendar view follows event changes", () => {
  it("shows an event created from the Calendar view on its day, without changing month", async () => {
    await calendarReady();
    h.onCreate = () => server.push(ev("n", at(18)));

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Create event" }));
    await user.click(screen.getByRole("button", { name: "Finish creating (test)" }));

    await waitFor(() => expect(eventIn(cell(calendar(), "Friday, December 18"), "n")).not.toBeNull());
    expect(within(calendar()).getByText(/^2 events/)).toBeInTheDocument();
  });

  it("shows an event added elsewhere, and drops one deleted elsewhere, at the regular refresh", async () => {
    await calendarReady();

    server = [ev("b", at(20))];
    await refresh();

    await waitFor(() => expect(eventIn(cell(calendar(), "Sunday, December 20"), "b")).not.toBeNull());
    expect(eventIn(calendar(), "a")).toBeNull();
  });

  it("moves a rescheduled event to its new day at the regular refresh", async () => {
    await calendarReady();

    server = [ev("a", at(22))];
    await refresh();

    await waitFor(() => expect(eventIn(cell(calendar(), "Tuesday, December 22"), "a")).not.toBeNull());
    expect(eventIn(cell(calendar(), "Saturday, December 12"), "a")).toBeNull();
  });

  it("keeps the month being viewed, without a Loading flash, while it refreshes", async () => {
    await calendarReady();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Next month" }));
    await screen.findByRole("region", { name: "Event calendar, January 2027" });
    await waitFor(() => expect(within(calendar("January 2027")).queryByText("Loading…")).toBeNull());

    // Reads of January: the month on screen is what the refresh re-reads.
    const januaryReads = () => vi.mocked(api.get).mock.calls
      .filter(([u, c]) => u === "/events" && c?.params?.date_from && new Date(c.params.date_from).getMonth() === 0).length;
    const before = januaryReads();

    server.push(ev("j", at(7, 1, 2027)));
    await refresh();
    expect(within(calendar("January 2027")).queryByText("Loading…")).toBeNull();

    await waitFor(() => expect(eventIn(cell(calendar("January 2027"), "Thursday, January 7"), "j")).not.toBeNull());
    expect(januaryReads()).toBe(before + 1);
    expect(screen.getByRole("region", { name: "Event calendar, January 2027" })).toBeInTheDocument();
  });

  it("keeps the month on screen when a background refresh fails", async () => {
    await calendarReady();

    failWindowed = true;
    await refresh();
    await act(async () => {});

    expect(screen.queryByText("Couldn't load the calendar")).toBeNull();
    expect(eventIn(cell(calendar(), "Saturday, December 12"), "a")).not.toBeNull();
  });

  it("still offers Retry when the month cannot be read at all", async () => {
    failWindowed = true;
    renderEvents("/organization/events?view=calendar&month=2026-12");
    expect(await screen.findByText("Couldn't load the calendar")).toBeInTheDocument();

    failWindowed = false;
    await userEvent.setup().click(screen.getByRole("button", { name: /retry|try again/i }));
    await waitFor(() => expect(eventIn(cell(calendar(), "Saturday, December 12"), "a")).not.toBeNull());
  });
});
