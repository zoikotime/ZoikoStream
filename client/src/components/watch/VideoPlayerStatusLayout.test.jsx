// Bug #18: broadcast status on the viewer's player overlapped the UI around it.
//
// Measured in Edge on the watch page at phone widths (320-390px; the 16:9 player is then
// ~160-200px tall): the top-right "N watching" badge sat on the host's avatar, and the
// control bar's "● LIVE" indicator and buttons sat on the host's name and the broadcast status
// line ("On air now", "Waiting for the host's camera…", "Reconnecting…", the paused notice).
// Below sm the control bar is always on screen - a phone has no hover to reveal it - but the
// placeholder was centred over the whole player as if it were not there.
//
// jsdom has no layout, so these pin the arithmetic the fix rests on: below sm the live
// placeholder reserves exactly the bars' height, and the host is one compact row.
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("../../hooks/useLiveKitViewer", async (importOriginal) => {
  const { resolveQuality } = await importOriginal();
  return {
    resolveQuality,
    default: () => ({
      mediaRef: { current: null }, connected: false, reconnecting: false, hasVideo: false,
      hasAudio: false, error: null, streamPaused: false, stopped: false, hasVideoPublication: false,
      videoLayers: [], quality: "auto", selectQuality: vi.fn(),
      micOn: false, micError: null, toggleMic: vi.fn(), enableMic: vi.fn(), micLive: false,
    }),
  };
});
vi.mock("../../ui/Toast", () => ({ notify: { error: vi.fn(), success: vi.fn(), alert: vi.fn(), info: vi.fn() } }));

import VideoPlayer from "./VideoPlayer";
import { ThemeProvider } from "../../theme/ThemeContext";

const LIVE = { id: "e1", name: "Town hall", status: "Live", host: "Priya Raman", accent: "violet" };
const ENDED = { ...LIVE, status: "Completed" };

const show = (event, watch = { id: "e1", status: "live" }, props = {}) =>
  render(
    <ThemeProvider>
      <VideoPlayer event={event} viewers={12345} watch={watch} {...props} />
    </ThemeProvider>
  );

const classes = (el) => el.className.split(/\s+/);
// Tailwind's spacing scale: one step is 0.25rem.
const rem = (el, prefix) => {
  const hit = classes(el).find((c) => c.startsWith(`${prefix}-`) && /^\d+(\.\d+)?$/.test(c.slice(prefix.length + 1)));
  return hit ? Number(hit.slice(prefix.length + 1)) * 0.25 : 0;
};

describe("below sm, the live placeholder keeps clear of the bars", () => {
  it("reserves exactly the always-visible control bar's height", () => {
    show(LIVE);
    const bar = screen.getAllByRole("button", { name: /^(play|pause)$/i })
      .map((b) => b.closest("div.absolute.inset-x-0.bottom-0"))
      .find(Boolean);
    // The reason: below sm the bar is shown without hover.
    expect(classes(bar)).toEqual(expect.arrayContaining(["opacity-100", "sm:opacity-0"]));
    const button = bar.querySelector("button");
    const barHeight = 2 * rem(bar, "p") + rem(button, "h");
    const placeholder = screen.getByTestId("player-placeholder");
    expect(rem(placeholder, "pb")).toBe(barHeight);
    // ...and the status badges along the top (p-3 plus a 1.5rem badge).
    expect(rem(placeholder, "pt")).toBeGreaterThanOrEqual(0.75 + 1.5);
    // From sm up the bar only shows on hover and the placeholder is centred as before.
    expect(classes(placeholder)).toEqual(expect.arrayContaining(["sm:pt-0", "sm:pb-0"]));
  });

  it("shows the host as one compact row, and the broadcast status beside it", () => {
    show(LIVE);
    const host = screen.getByTestId("player-host");
    expect(classes(host)).toEqual(expect.arrayContaining(["flex", "items-center", "sm:flex-col"]));
    expect(classes(host)).not.toContain("flex-col");
    const avatar = host.firstElementChild;
    expect(avatar).toHaveTextContent("PR");
    expect(classes(avatar)).toEqual(expect.arrayContaining(["h-9", "w-9", "sm:h-24", "sm:w-24"]));
    expect(screen.getByText("On air now")).toBeInTheDocument();
    expect(screen.getByText("Priya Raman")).toBeInTheDocument();
  });

  it("keeps the paused status inside the reserved space", () => {
    show(LIVE, { id: "e1", status: "live", media_status: "reconnecting" }, { interrupted: true });
    const placeholder = screen.getByTestId("player-placeholder");
    expect(placeholder).toContainElement(screen.getByTestId("player-host"));
    expect(rem(placeholder, "pb")).toBeGreaterThan(0);
  });
});

describe("the ended placeholder (replay states) is unchanged", () => {
  it("reserves nothing and renders as before", () => {
    show(ENDED, { id: "e1", status: "ended", replay_state: "expired" });
    const placeholder = screen.getByTestId("player-placeholder");
    expect(classes(placeholder)).not.toContain("pt-10");
    expect(classes(placeholder)).not.toContain("pb-16");
  });
});
