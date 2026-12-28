// The Media console's summary cards.
//
// Reported: Recordings read 131 while Failed 84 + Ready 30 + Unverified 3 made 117. The server
// already counted the other 14 — as `processing` and `in_progress` — and the page dropped both.
// Every category the server counts has a card now, so the cards add up to the total.
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

vi.mock("../../api", () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  errMsg: (e) => e?.message ?? "failed",
  diagnoseLoadError: (e) => e?.message ?? "failed to load",
  AUTH_EXPIRED_EVENT: "zoiko:auth-expired",
}));
vi.mock("../../auth/AuthContext", () => ({
  useAuth: () => ({ user: { id: "u-me", full_name: "Ada Ops", role: "super_admin" }, logout: vi.fn() }),
}));

import api from "../../api";
import { ThemeProvider } from "../../theme/ThemeContext";
import Media from "./Media";

const BREAKDOWN = ["Ready (file confirmed)", "Unverified", "Processing", "In progress", "Failed"];

const show = async (summary, rows = []) => {
  vi.mocked(api.get).mockImplementation((url) =>
    url === "/admin/recordings/summary"
      ? (summary ? Promise.resolve({ data: summary }) : Promise.reject(new Error("down")))
      : Promise.resolve({ data: rows }));
  render(<ThemeProvider><MemoryRouter><Media /></MemoryRouter></ThemeProvider>);
  await screen.findByText("Recordings", { selector: "p" });
};
const figure = (label) => screen.getByText(label, { selector: "p" }).nextElementSibling.textContent;
const settled = (total) => waitFor(() => expect(figure("Recordings")).toBe(String(total)));

beforeEach(() => vi.clearAllMocks());

describe("the recording breakdown", () => {
  it("accounts for all 131 recordings in the reported case", async () => {
    await show({ total: 131, by_state: { failed: 84, ready: 30, unverified: 3, processing: 11, in_progress: 3, other: 0 }, by_status: {} });
    await settled(131);
    expect(figure("Processing")).toBe("11");
    expect(figure("In progress")).toBe("3");
    expect(BREAKDOWN.reduce((n, l) => n + Number(figure(l)), 0)).toBe(131);
    expect(screen.queryByText("Other", { selector: "p" })).toBeNull();
  });

  it("shows Other when a recording has a status the console does not know", async () => {
    await show({ total: 10, by_state: { failed: 1, ready: 2, unverified: 1, processing: 1, in_progress: 1, other: 4 }, by_status: { null: 3, archived: 1 } });
    await settled(10);
    expect(figure("Other")).toBe("4");
    expect([...BREAKDOWN, "Other"].reduce((n, l) => n + Number(figure(l)), 0)).toBe(10);
  });

  it("shows a dash on every card, never a zero, while the figures are unknown", async () => {
    await show(null);
    for (const label of ["Recordings", ...BREAKDOWN]) expect(figure(label)).toBe("—");
  });
});

describe("finding those recordings in the table", () => {
  it("offers processing in the status filter and asks the server for it", async () => {
    await show({ total: 1, by_state: { failed: 0, ready: 0, unverified: 0, processing: 1, in_progress: 0, other: 0 }, by_status: { processing: 1 } });
    await settled(1);
    fireEvent.change(screen.getByLabelText("Filter by status"), { target: { value: "processing" } });
    await waitFor(() => expect(vi.mocked(api.get).mock.calls.filter(([u]) => u === "/admin/recordings").at(-1)[1].params.status).toBe("processing"));
  });
});
