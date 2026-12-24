// Bug report (Dec 23, 2026) #3: a wall of "Cannot go live" / "Slow down" toasts. The go-live
// countdown called onDone on every render once it reached zero, and the console passes a new
// function on each render, so one expired countdown kept re-sending Go Live.
import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Countdown } from "./StudioStage";

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-24T10:00:00Z"));
});
afterEach(() => vi.useRealTimers());

const inSeconds = (n) => new Date(Date.now() + n * 1000).toISOString();

describe("the go-live countdown", () => {
  it("fires once at zero, however often the console re-renders afterwards", () => {
    const done = vi.fn();
    const until = inSeconds(3);
    const { rerender } = render(<Countdown until={until} onDone={() => done()} />);
    expect(screen.getByText("3")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(2000));
    expect(done).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(1500));
    expect(done).toHaveBeenCalledTimes(1);
    for (let i = 0; i < 40; i += 1) rerender(<Countdown until={until} onDone={() => done()} />);
    act(() => vi.advanceTimersByTime(10_000));
    expect(done).toHaveBeenCalledTimes(1);
  });

  it("calls the newest handler, not the one from when it started", () => {
    const first = vi.fn();
    const latest = vi.fn();
    const until = inSeconds(2);
    const { rerender } = render(<Countdown until={until} onDone={first} />);
    rerender(<Countdown until={until} onDone={latest} />);
    act(() => vi.advanceTimersByTime(2500));
    expect(first).not.toHaveBeenCalled();
    expect(latest).toHaveBeenCalledTimes(1);
  });

  it("does nothing for a deadline already past when the console opens", () => {
    const done = vi.fn();
    render(<Countdown until={inSeconds(-30)} onDone={done} />);
    act(() => vi.advanceTimersByTime(5000));
    expect(done).not.toHaveBeenCalled();
  });
});
