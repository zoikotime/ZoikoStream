// Bug report #2: a scheduled event weeks away showed "Event ends in 602 HRS : 45 MINS : 08
// SECS" in the viewer waiting room. The countdown must say "Event starts in" (counting to
// start_time) until the broadcast goes live, and "Event ends in" (counting to end_time) only
// after that.
import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import EventCountdown from "./EventCountdown";

// The report's own scenario: an event on 30 Dec 2026, 11:00–15:00 IST (05:30–09:30 UTC),
// opened at the moment that leaves exactly 602:45:08 until its START (and 606:45:08 until
// its end — what the old card counted to).
const START = "2026-12-30T05:30:00Z";
const END = "2026-12-30T09:30:00Z";
const NOW = new Date("2026-12-05T02:44:52Z");

const at = (iso, offsetMs) => new Date(new Date(iso).getTime() + offsetMs);
/** [hrs, mins, secs] as rendered. */
const digits = () => [...document.querySelectorAll(".zk-tnum")].map((n) => n.textContent);
const tick = (ms) => act(() => { vi.advanceTimersByTime(ms); });

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
});
afterEach(() => {
  vi.useRealTimers();
});

describe("before the event goes live", () => {
  it("reads 'Event starts in' and counts to the START, never 'Event ends in'", () => {
    render(<EventCountdown preLive startISO={START} endISO={END} />);
    expect(screen.getByText("Event starts in")).toBeInTheDocument();
    expect(screen.queryByText("Event ends in")).toBeNull();
    expect(digits()).toEqual(["602", "45", "08"]);
  });

  it("ticks down every second as the start approaches", () => {
    render(<EventCountdown preLive startISO={START} endISO={END} />);
    tick(1000);
    expect(digits()).toEqual(["602", "45", "07"]);
    tick(60_000);
    expect(digits()).toEqual(["602", "44", "07"]);
    expect(screen.getByText("Event starts in")).toBeInTheDocument();
  });

  it("runs through the last seconds and then goes away at the start, without flipping to 'ends in'", () => {
    vi.setSystemTime(at(START, -3000));
    const { container } = render(<EventCountdown preLive startISO={START} endISO={END} />);
    expect(digits()).toEqual(["00", "00", "03"]);
    tick(2000);
    expect(digits()).toEqual(["00", "00", "01"]);
    tick(1000);
    expect(container).toBeEmptyDOMElement();
    tick(5000);
    expect(screen.queryByText(/Event (starts|ends) in/)).toBeNull();
  });

  it("shows nothing for a host running late (start passed, not live yet) rather than 'ends in'", () => {
    vi.setSystemTime(at(START, 10 * 60_000));
    const { container } = render(<EventCountdown preLive startISO={START} endISO={END} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("shows nothing without a start time, even when an end time is known", () => {
    const { container } = render(<EventCountdown preLive startISO={null} endISO={END} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("shows nothing for an unparseable start time", () => {
    const { container } = render(<EventCountdown preLive startISO="not-a-date" endISO={END} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("once the event is live", () => {
  it("reads 'Event ends in' and counts to the END", () => {
    vi.setSystemTime(at(START, 60_000));
    render(<EventCountdown startISO={START} endISO={END} />);
    expect(screen.getByText("Event ends in")).toBeInTheDocument();
    expect(screen.queryByText("Event starts in")).toBeNull();
    expect(digits()).toEqual(["03", "59", "00"]);
  });

  it("switches from 'starts in' to 'ends in' when the page's state goes live", () => {
    const { rerender } = render(<EventCountdown preLive startISO={START} endISO={END} />);
    expect(screen.getByText("Event starts in")).toBeInTheDocument();
    rerender(<EventCountdown preLive={false} startISO={START} endISO={END} />);
    expect(screen.getByText("Event ends in")).toBeInTheDocument();
    expect(screen.queryByText("Event starts in")).toBeNull();
    expect(digits()).toEqual(["606", "45", "08"]);
  });

  it("shows nothing when the event carries no end time (unchanged behaviour)", () => {
    const { container } = render(<EventCountdown startISO={START} endISO={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("shows nothing once the end time has passed (unchanged behaviour)", () => {
    vi.setSystemTime(at(END, 1000));
    const { container } = render(<EventCountdown startISO={START} endISO={END} />);
    expect(container).toBeEmptyDOMElement();
  });
});
