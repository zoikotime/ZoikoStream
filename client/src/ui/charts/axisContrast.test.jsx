// Chart axis labels stay readable in dark mode.
//
// Report: on the organization dashboard's Event Analytics Overview, in dark mode, the dates
// under "Viewers over time" were barely legible. AreaTrend painted them slate-600 (#475569),
// 2.6:1 on the console's near-black panel; the shared AreaChart / LineChart axis (Platform
// Analytics) was slate-500 (#64748b), 3.75:1 on its slate-900 card. WCAG AA asks 4.5:1 of
// 11px text. Both now take the chart theme's single axis colour. Light mode keeps its colour.
//
// Recharts paints each tick label with the axis stroke as its `fill`, so that attribute is
// the label colour. It is measured against the darkest and the lightest dark surface a chart
// sits on: the console panel (#0a0a0a, white/4% over neutral-950) and a slate-900 card.
import { act, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("recharts", async (importOriginal) => {
  const real = await importOriginal();
  const { Children, cloneElement } = await import("react");
  // ResponsiveContainer measures its parent, which jsdom reports as 0x0.
  return { ...real, ResponsiveContainer: ({ children }) => cloneElement(Children.only(children), { width: 520, height: 220 }) };
});

import { ThemeProvider } from "../../theme/ThemeContext";
import { AreaChart, AreaTrend } from "./index";

const DARK_SURFACES = { "console panel": "#0a0a0a", "slate-900 card": "#0f172b" };
const LIGHT_AXIS = "#94a3b8"; // unchanged

const luminance = (hex) => {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const contrast = (a, b) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

const DATA = [
  { label: "Nov 20", value: 0 }, { label: "Nov 27", value: 1 },
  { label: "Dec 04", value: 0 }, { label: "Dec 11", value: 2 },
];

const CHARTS = {
  "AreaTrend (Event Analytics Overview, Event Insights)": () => (
    <AreaTrend data={DATA} showX name="Peak viewers" labelName="Date" />
  ),
  "AreaChart (Platform Analytics, API Traffic)": () => (
    <AreaChart title="Events created" data={DATA} keys={[{ key: "value", name: "Events", color: "#f59e0b" }]} />
  ),
};

async function tickColours(theme, Chart) {
  localStorage.setItem("theme", theme);
  const { container, unmount } = render(<ThemeProvider><Chart /></ThemeProvider>);
  await act(async () => { await new Promise((r) => setTimeout(r, 30)); });
  const ticks = [...container.querySelectorAll("text.recharts-cartesian-axis-tick-value")];
  const colours = [...new Set(ticks.map((t) => t.getAttribute("fill")))];
  unmount();
  return { count: ticks.length, colours };
}

afterEach(() => {
  localStorage.removeItem("theme");
  document.documentElement.classList.remove("dark");
});

describe.each(Object.entries(CHARTS))("%s axis labels", (_name, Chart) => {
  it("meet WCAG AA (4.5:1) on every dark chart surface", async () => {
    const { count, colours } = await tickColours("dark", Chart);
    expect(count).toBeGreaterThan(0);
    const failing = colours.flatMap((fill) => Object.entries(DARK_SURFACES)
      .map(([surface, bg]) => ({ fill, surface, ratio: +contrast(fill, bg).toFixed(2) }))
      .filter((m) => m.ratio < 4.5));
    expect(failing).toEqual([]);
  });

  it("keep their light-mode colour", async () => {
    const { count, colours } = await tickColours("light", Chart);
    expect(count).toBeGreaterThan(0);
    expect(colours).toEqual([LIGHT_AXIS]);
  });
});
