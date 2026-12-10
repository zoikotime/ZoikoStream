import { useEffect, useMemo, useState } from "react";
import { FiAlertTriangle, FiChevronLeft, FiChevronRight } from "react-icons/fi";
import api from "../../api";
import OrganizationErrorState from "../../components/organization/OrganizationErrorState";
import { ConsoleButton as Button } from "../../ui/Button";
import { CONSOLE, cx, focusRing, panelSurface } from "../../ui/tokens";
import { displayStatusOf, statusMeta } from "../../data/events";
import { dayKey, monthKey, overlapping, parseMonth } from "../../data/eventCalendar";
import useMediaQuery from "../../hooks/useMediaQuery";

// Events › Calendar (ZST-UX-NAV-001 §5, events.calendar: "Calendar and scheduling conflicts").
// One month of the organization's events, placed on the day they start in YOUR zone, with
// events in valid, overlapping scheduled intervals marked. The badge counts distinct involved
// events, not pairs. The month is in the URL (?month=YYYY-MM) so it survives Back and a reload.
//
// Read-only: a day shows what is scheduled; opening an event goes to its workspace.

const MAX = 100; // /events page_size ceiling — past it the calendar says so rather than hide rows
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
// Phones (bug #16): the seven-day grid needs 720px, more than a phone has, so it scrolled
// sideways — days past the screen edge, time labels cut at it, titles down to one letter.
// Below 768px the same month is a day-by-day agenda instead; from 768px it is the grid.
// Rendered one or the other (not both, hidden by CSS), so each event is one control.
const PHONE = "(max-width: 767.98px)";
const DOT = {
  brand: "bg-violet-500", info: "bg-blue-500", warning: "bg-amber-500",
  danger: "bg-rose-500", success: "bg-green-500", neutral: "bg-slate-400",
};

// `refresh`: the Events page's refresh counter. Each change re-reads the month on screen, so an
// event added, rescheduled or deleted — here or anywhere else — shows without changing month
// (bug #21). Loading is keyed on the month alone, so a refresh never flashes "Loading…".
export default function EventsCalendar({ month: monthParam, onMonth, onOpen, refresh }) {
  const month = parseMonth(monthParam);
  const key = monthKey(month);
  const [state, setState] = useState({ key: null, data: null, error: null });
  const [tick, setTick] = useState(0);
  const phone = useMediaQuery(PHONE);

  useEffect(() => {
    let alive = true;
    const from = new Date(month.getFullYear(), month.getMonth(), 1);
    const to = new Date(month.getFullYear(), month.getMonth() + 1, 1);
    api.get("/events", {
      params: {
        date_from: from.toISOString(), date_to: to.toISOString(),
        sort_by: "start_time", order: "asc", page_size: MAX,
      },
    })
      .then((r) => alive && setState({ key, data: r.data, error: null }))
      // A failed re-read of the month already on screen keeps it, as the list does; a month
      // that never loaded still says so and offers Retry.
      .catch((e) => alive && setState((prev) => (prev.key === key && prev.data ? prev : { key, data: null, error: e })));
    return () => {
      alive = false;
    };
    // `month` is derived from `key`; the key is the dependency.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, tick, refresh]);

  const items = useMemo(() => (state.key === key ? state.data?.items || [] : []), [state, key]);
  const clash = useMemo(() => overlapping(items), [items]);
  const byDay = useMemo(() => {
    const map = {};
    for (const e of items) {
      if (!e.start_time) continue;
      const k = dayKey(new Date(e.start_time));
      (map[k] ||= []).push(e);
    }
    return map;
  }, [items]);

  // Monday-first grid covering the whole month.
  const first = new Date(month.getFullYear(), month.getMonth(), 1);
  const lead = (first.getDay() + 6) % 7;
  const daysInMonth = new Date(month.getFullYear(), month.getMonth() + 1, 0).getDate();
  const cells = Array.from({ length: Math.ceil((lead + daysInMonth) / 7) * 7 }, (_, i) => {
    const day = i - lead + 1;
    return day >= 1 && day <= daysInMonth ? new Date(month.getFullYear(), month.getMonth(), day) : null;
  });
  const days = cells.filter(Boolean);
  const today = dayKey(new Date());
  const label = month.toLocaleDateString("en-US", { month: "long", year: "numeric" });
  const shift = (n) => onMonth(monthKey(new Date(month.getFullYear(), month.getMonth() + n, 1)));
  const loading = state.key !== key;

  if (state.error && state.key === key) {
    return <OrganizationErrorState error={state.error} onRetry={() => setTick((t) => t + 1)} title="Couldn't load the calendar" />;
  }

  return (
    <section aria-label={`Event calendar, ${label}`} className={cx(panelSurface, "overflow-hidden")}>
      <div className={cx("flex flex-wrap items-center justify-between gap-3 border-b px-4 py-3", CONSOLE.divider)}>
        {/* Wraps rather than overflows on the narrowest phones; the label keeps its fixed width
            from 768px, so the month controls do not shift as the month name changes there. */}
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="secondary" size="sm" iconOnly leftIcon={FiChevronLeft} aria-label="Previous month" onClick={() => shift(-1)} />
          <h2 className={cx("text-center font-semibold md:min-w-[10rem]", CONSOLE.heading)} aria-live="polite">{label}</h2>
          <Button variant="secondary" size="sm" iconOnly leftIcon={FiChevronRight} aria-label="Next month" onClick={() => shift(1)} />
          <Button variant="ghost" size="sm" onClick={() => onMonth("")}>Today</Button>
        </div>
        <p className={cx("text-[12px]", CONSOLE.faint)}>
          {loading
            ? "Loading…"
            : `${items.length}${state.data?.total > items.length ? ` of ${state.data.total}` : ""} event${items.length === 1 ? "" : "s"} · times in your zone`}
          {clash.pairCount > 0 && (
            <span className="ml-2 inline-flex items-center gap-1 font-semibold text-amber-700 dark:text-amber-300">
              <FiAlertTriangle aria-hidden="true" /> {clash.pairCount} overlapping
            </span>
          )}
        </p>
      </div>
      {phone ? (
        <MonthAgenda days={days} byDay={byDay} clash={clash} today={today} label={label} loading={loading} onOpen={onOpen} />
      ) : (
      <div className="overflow-x-auto">
        <div className="grid min-w-[720px] grid-cols-7">
          {WEEKDAYS.map((d) => (
            <div key={d} className={cx("border-b px-2 py-1.5 text-[11px] font-semibold uppercase tracking-wider", CONSOLE.divider, CONSOLE.faint)}>
              {d}
            </div>
          ))}
          {cells.map((date, i) => {
            const k = date ? dayKey(date) : `pad-${i}`;
            const list = date ? byDay[k] || [] : [];
            return (
              <div
                key={k}
                className={cx(
                  "min-h-[104px] border-b border-r p-1.5",
                  CONSOLE.divider,
                  !date && "bg-slate-50/60 dark:bg-white/[0.02]"
                )}
              >
                {date && (
                  <>
                    <p
                      className={cx(
                        "mb-1 inline-grid h-6 min-w-6 place-items-center rounded-full px-1 text-[12px] font-semibold",
                        k === today ? "bg-violet-600 text-white" : CONSOLE.muted
                      )}
                      aria-label={date.toLocaleDateString("en-US", { weekday: "long", month: "long", day: "numeric" })}
                    >
                      {date.getDate()}
                    </p>
                    <ul className="space-y-1">
                      {list.slice(0, 3).map((e) => {
                        const st = statusMeta(displayStatusOf(e));
                        const time = new Date(e.start_time).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
                        return (
                          <li key={e.id}>
                            <button
                              type="button"
                              onClick={() => onOpen(e.id)}
                              title={`${e.title || "Untitled event"} · ${st.label}${clash.has(e.id) ? " · overlaps another event" : ""}`}
                              className={cx(
                                "flex w-full items-center gap-1.5 truncate rounded px-1.5 py-1 text-left text-[11px]",
                                clash.has(e.id)
                                  ? "bg-amber-50 ring-1 ring-amber-300 dark:bg-amber-500/10 dark:ring-amber-500/40"
                                  : "bg-slate-100 dark:bg-white/[0.06]",
                                "hover:bg-violet-50 dark:hover:bg-violet-500/15",
                                focusRing
                              )}
                            >
                              <span aria-hidden="true" className={cx("h-1.5 w-1.5 shrink-0 rounded-full", DOT[st.tone] || DOT.neutral)} />
                              <span className={cx("shrink-0 tabular-nums", CONSOLE.faint)}>{time}</span>
                              <span className={cx("truncate font-medium", CONSOLE.heading)}>{e.title || "Untitled event"}</span>
                              <span className="sr-only">
                                , {st.label}{clash.has(e.id) ? ", overlaps another event" : ""}
                              </span>
                            </button>
                          </li>
                        );
                      })}
                      {list.length > 3 && (
                        <li className={cx("px-1.5 text-[11px]", CONSOLE.faint)}>+{list.length - 3} more</li>
                      )}
                    </ul>
                  </>
                )}
              </div>
            );
          })}
        </div>
      </div>
      )}
    </section>
  );
}

const longDay = (d) => d.toLocaleDateString("en-US", { weekday: "long", month: "long", day: "numeric" });
const shortDay = (d) => d.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric" });

// The phone layout (bug #16): the month as a list of days, from the same events, overlap marks
// and day placement as the grid. A day with events lists every one of them — whole time, whole
// title (wrapping), status, and the overlap mark — each opening its workspace as in the grid.
// Days in between with nothing on are folded into one "No events" line; today is always its
// own line, so the reader can find where they are in the month.
function MonthAgenda({ days, byDay, clash, today, label, loading, onOpen }) {
  // Nothing to list until the month has answered, rather than a "No events" that isn't true.
  if (loading) return <div className="min-h-[8rem]" />;

  // The grid's day lists, read-only here: every event of a day is listed, so each is listed
  // once (by id) and earliest first. Undated events have no day, in either layout.
  const dayList = (k) => {
    const seen = new Set();
    return (byDay[k] || [])
      .filter((e) => !seen.has(e.id) && seen.add(e.id))
      .sort((a, b) => new Date(a.start_time) - new Date(b.start_time));
  };
  const rows = [];
  for (const date of days) {
    const k = dayKey(date);
    const list = dayList(k);
    const last = rows[rows.length - 1];
    if (list?.length) rows.push({ k, date, list });
    else if (last && !last.list && last.k !== today && k !== today) last.end = date;
    else rows.push({ k, date, end: date });
  }
  if (rows.every((r) => !r.list) && !rows.some((r) => r.k === today)) {
    return <p className={cx("px-4 py-6 text-[13px]", CONSOLE.muted)}>No events in {label}.</p>;
  }

  return (
    <ol aria-label={`Events by day, ${label}`} className={cx("divide-y", CONSOLE.divideY)}>
      {rows.map((row) => {
        const isToday = row.k === today;
        const todayTag = isToday && (
          <span className="rounded-full bg-violet-600 px-2 py-0.5 text-[11px] font-semibold text-white">Today</span>
        );
        if (!row.list) {
          const span = row.end > row.date ? `${shortDay(row.date)} – ${shortDay(row.end)}` : shortDay(row.date);
          return (
            <li key={row.k} className={cx("flex flex-wrap items-center gap-2 px-4 py-2.5 text-[12.5px]", CONSOLE.muted)}>
              <span>{span} · No events</span>
              {todayTag}
            </li>
          );
        }
        return (
          <li key={row.k} className="px-4 py-3">
            <h3 className={cx("flex flex-wrap items-center gap-2 text-[13px] font-semibold", CONSOLE.heading)}>
              {longDay(row.date)} {todayTag}
            </h3>
            <ul className="mt-2 space-y-1.5">
              {row.list.map((e) => {
                const st = statusMeta(displayStatusOf(e));
                const overlaps = clash.has(e.id);
                const time = new Date(e.start_time).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
                return (
                  <li key={e.id}>
                    <button
                      type="button"
                      onClick={() => onOpen(e.id)}
                      className={cx(
                        "flex w-full items-start gap-3 rounded-lg px-3 py-2.5 text-left",
                        overlaps
                          ? "bg-amber-50 ring-1 ring-amber-300 dark:bg-amber-500/10 dark:ring-amber-500/40"
                          : "bg-slate-100 dark:bg-white/[0.06]",
                        "hover:bg-violet-50 dark:hover:bg-violet-500/15",
                        focusRing
                      )}
                    >
                      <span aria-hidden="true" className={cx("mt-1.5 h-2 w-2 shrink-0 rounded-full", DOT[st.tone] || DOT.neutral)} />
                      <time dateTime={e.start_time} className={cx("min-w-[3.75rem] shrink-0 whitespace-nowrap text-[12.5px] leading-5 tabular-nums", CONSOLE.body)}>
                        {time}
                      </time>
                      {/* The sr-only commas make the button's name "11:30 AM, Title, Scheduled",
                          as the grid's is, rather than the parts run together. */}
                      <span className="sr-only">, </span>
                      <span className="min-w-0 flex-1">
                        <span className={cx("block break-words text-[13.5px] font-medium leading-5", CONSOLE.heading)}>
                          {e.title || "Untitled event"}
                        </span>
                        {/* body, not muted: muted (slate-500) is 4.35:1 on the slate-100 entry. */}
                        <span className={cx("mt-0.5 flex flex-wrap items-center gap-x-2 text-[12px]", CONSOLE.body)}>
                          <span className="sr-only">, </span>
                          <span>{st.label}</span>
                          {overlaps && (
                            <span className="inline-flex items-center gap-1 font-semibold text-amber-700 dark:text-amber-300">
                              <span className="sr-only">, </span>
                              <FiAlertTriangle aria-hidden="true" /> Overlaps another event
                            </span>
                          )}
                        </span>
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </li>
        );
      })}
    </ol>
  );
}
