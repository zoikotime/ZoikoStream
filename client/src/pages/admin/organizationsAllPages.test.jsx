// Bug report (Dec 23, 2026) #15: with 101 organizations the console still said 100, because it
// counted the first page of the API's 100-row maximum.
import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom";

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
import Organizations from "./Organizations";

const org = (i) => ({
  id: `o-${i}`, name: `Org ${i}`, domain: null, plan: "Starter", status: i === 100 ? "suspended" : "active",
  users_count: 0, events_count: 0, bandwidth_gb: 0, storage_used_gb: 0, region: "US East",
  subscription_status: "active", created_at: "2026-10-01T00:00:00Z",
});

const show = () => render(
  <ThemeProvider><MemoryRouter><Routes>
    <Route element={<Outlet context={{ state: { elevation: null }, unknown: false, reload: vi.fn() }} />}>
      <Route path="/" element={<Organizations />} />
    </Route>
  </Routes></MemoryRouter></ThemeProvider>);

const orgCalls = () => vi.mocked(api.get).mock.calls.filter(([u]) => u === "/admin/organizations");

let all;
beforeEach(() => {
  vi.clearAllMocks();
  // Reduced motion: the counters show their value at once instead of counting up to it.
  window.matchMedia = (query) => ({ matches: /reduce/.test(query), addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
  vi.mocked(api.get).mockImplementation((url, cfg) => {
    if (url !== "/admin/organizations") return Promise.resolve({ data: [] });
    const { page = 1, page_size: size = 20 } = cfg?.params || {};
    return Promise.resolve({ data: { items: all.slice((page - 1) * size, page * size), total: all.length, page, page_size: size } });
  });
});

describe("the organization list", () => {
  it("counts all 101 organizations, not the first page of them", async () => {
    all = Array.from({ length: 101 }, (_, i) => org(i + 1));
    show();
    await waitFor(() => expect(orgCalls()).toHaveLength(2));
    expect(orgCalls().map(([, cfg]) => cfg.params)).toEqual([{ page: 1, page_size: 100 }, { page: 2, page_size: 100 }]);
    const tile = (label) => screen.getByText(label, { selector: "p" }).parentElement;
    await waitFor(() => expect(tile("Total")).toHaveTextContent("Total101"));
    expect(tile("Active")).toHaveTextContent("Active100");
  });

  it("asks once when everything fits on one page", async () => {
    all = [org(1), org(2)];
    show();
    await screen.findAllByText("Org 1");
    expect(orgCalls()).toHaveLength(1);
  });
});
