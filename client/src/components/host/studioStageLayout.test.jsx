// Bug #18: broadcast status on the studio monitor overlapped the UI around it.
//
// Measured in Edge at phone widths (320-414px, where the 16:9 panel is ~170-230px tall): the
// centre message ("Preview is off", "Your camera is off", "Broadcasting audio only", ...) ran
// over the publish status line ("Live — this feed is being published to viewers.") and the
// mic chip below it, and at 320px the "Start preview" button was cut off entirely. The state
// chip, the centre message and the publish status were three layers each positioned over the
// whole panel, so nothing kept them apart once the panel was shorter than their content.
//
// jsdom has no layout, so these pin the structure that makes the overlap impossible below lg
// (three bands in one flex column, on a panel that may grow past 16:9) and that lg and up -
// a wide panel, where the measurement found no overlap - keeps its layering exactly.
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("../../hooks/useInterval", () => ({ default: () => {} }));

import StudioStage from "./StudioStage";

const OFF = { videoRef: () => {}, actual: null, active: false, error: null, phase: "idle", videoTrack: null };
const ON = { ...OFF, active: true, phase: "ready", videoTrack: {}, actual: { width: 1280, height: 720, frameRate: 30 } };

const stage = (props) =>
  render(<StudioStage media={OFF} analytics={{ viewers: 42 }} recording={null} {...props} />);

const band = (name) => screen.getByTestId(`stage-overlay-${name}`);
const classes = (el) => el.className.split(/\s+/);

describe("below lg the monitor's status is three bands in one column", () => {
  it("puts the state chip, the centre message and the publish status in their own bands, in order", () => {
    stage({ broadcast: { status: "preview" }, onStartPreview: () => {} });
    const panel = band("top").parentElement;
    expect(band("centre").parentElement).toBe(panel);
    expect(band("bottom").parentElement).toBe(panel);
    const bands = [...panel.children].map((c) => c.dataset.testid || "")
      .filter((id) => id.startsWith("stage-overlay-"));
    expect(bands).toEqual([
      "stage-overlay-top", "stage-overlay-centre", "stage-overlay-bottom",
    ]);
    expect(within(band("top")).getByText("Preview")).toBeInTheDocument();
    expect(within(band("centre")).getByText("Preview is off")).toBeInTheDocument();
    expect(within(band("centre")).getByRole("button", { name: /start preview/i })).toBeInTheDocument();
    expect(within(band("bottom")).getByText("Muted")).toBeInTheDocument();
  });

  it("lays the bands out in flow, with the centre taking only what the other two leave", () => {
    stage({ broadcast: { status: "live" }, media: ON, camera: false, mic: true, isPublishing: true });
    const panel = band("top").parentElement;
    expect(classes(panel)).toEqual(expect.arrayContaining(["max-lg:flex", "max-lg:flex-col"]));
    for (const name of ["top", "centre", "bottom"]) {
      expect(classes(band(name))).toContain("max-lg:relative");
    }
    expect(classes(band("top"))).toContain("max-lg:shrink-0");
    expect(classes(band("bottom"))).toContain("max-lg:shrink-0");
    expect(classes(band("centre"))).toContain("max-lg:flex-auto");
    // The scrims are decoration and take no band space.
    expect(classes(band("top").firstElementChild)).toContain("max-lg:absolute");
    expect(classes(band("bottom").firstElementChild)).toContain("max-lg:absolute");
  });

  it("grows past 16:9 rather than painting the bands over one another", () => {
    stage({ broadcast: { status: "preview" }, onStartPreview: () => {} });
    const panel = band("top").parentElement;
    // overflow: hidden makes a scroll container, which loses aspect-ratio's automatic
    // minimum (the panel then stays 16:9 whatever its content). clip clips the same way and
    // keeps it, so the panel grows only when its bands need more than 16:9.
    expect(classes(panel)).toEqual(expect.arrayContaining(["aspect-video", "max-lg:overflow-clip"]));
    expect(classes(panel)).not.toContain("max-lg:min-h-0");
  });

  it.each([
    ["on air", { broadcast: { status: "live" }, media: ON, camera: true, mic: true, isPublishing: true },
      "On air", null, "Live — this feed is being published to viewers."],
    ["camera off on air", { broadcast: { status: "live" }, media: ON, camera: false, mic: true, isPublishing: true },
      "On air", "Your camera is off", "Live — this feed is being published to viewers."],
    ["reconnecting", { broadcast: { status: "live" }, media: ON, camera: true, mic: true, isReconnecting: true },
      "Reconnecting", null, "Connection dropped — reconnecting to viewers…"],
    ["audio only", { broadcast: { status: "live" }, media: { ...ON, videoTrack: null }, mic: true, isPublishing: true },
      "On air", "Broadcasting audio only", "Live — this feed is being published to viewers."],
    ["camera blocked", { broadcast: { status: "preview" }, media: { ...OFF, error: "Camera access was blocked." }, onRetryPreview: () => {} },
      "Preview", "Camera unavailable", null],
  ])("keeps every %s status in its own band", (_name, props, chip, centre, bottom) => {
    stage(props);
    expect(within(band("top")).getByText(chip)).toBeInTheDocument();
    if (centre) expect(within(band("centre")).getByText(centre)).toBeInTheDocument();
    if (bottom) expect(within(band("bottom")).getByText(bottom)).toBeInTheDocument();
  });
});

describe("from lg up the wide panel keeps its layering", () => {
  it("still positions each band over the panel, on the same layer as before", () => {
    stage({ broadcast: { status: "preview" }, onStartPreview: () => {} });
    for (const name of ["top", "centre", "bottom"]) {
      expect(classes(band(name))).toEqual(expect.arrayContaining(["pointer-events-none", "absolute", "z-[2]"]));
      expect(classes(band(name)).filter((c) => c.startsWith("lg:"))).toEqual([]);
    }
    const panel = band("top").parentElement;
    expect(classes(panel)).toEqual(expect.arrayContaining([
      "overflow-hidden", "lg:aspect-auto", "lg:h-full", "lg:min-h-[180px]",
    ]));
  });
});
