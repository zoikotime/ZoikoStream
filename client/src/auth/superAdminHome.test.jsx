// Bug report (Dec 23, 2026) #13: a Super Admin signed in and landed on the Organization Admin
// dashboard, whose every menu item then sent them to the Super Admin console. A saved return
// address did it: /organization/dashboard was open to any signed-in account, its siblings not.
import { render, screen, waitFor } from "@testing-library/react";
import { Outlet } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const session = vi.hoisted(() => ({ value: null }));
vi.mock("./AuthContext", () => ({ AuthProvider: ({ children }) => children, useAuth: () => session.value }));
vi.mock("../api", () => ({
  default: { get: vi.fn(() => Promise.resolve({ data: {} })), post: vi.fn(() => Promise.resolve({ data: {} })) },
  errMsg: (e) => e?.message ?? "error",
  API_BASE: "http://localhost:8000",
  AUTH_EXPIRED_EVENT: "zoiko:auth-expired",
}));
vi.mock("../layouts/OrganizationLayout", () => ({ default: () => <div>organization shell <Outlet /></div> }));
vi.mock("../layouts/AdminLayout", () => ({ default: () => <div>platform shell <Outlet /></div> }));
vi.mock("../pages/organization/Dashboard", () => ({ default: () => <h1>organization dashboard</h1> }));
vi.mock("../pages/admin/Dashboard", () => ({ default: () => <h1>platform dashboard</h1> }));

import App from "../App";

const openAs = (role, path) => {
  session.value = { user: { id: "u1", role, organization_id: "o1" }, loading: false, unreachable: false, logout: vi.fn() };
  window.history.replaceState({}, "", path);
  return render(<App />);
};

beforeEach(() => window.history.replaceState({}, "", "/"));

describe("/organization/dashboard", () => {
  it("sends a Super Admin to the platform console, never showing the organization one", async () => {
    openAs("super_admin", "/organization/dashboard");
    expect(screen.queryByText(/organization shell/)).not.toBeInTheDocument();
    await waitFor(() => expect(window.location.pathname).toBe("/admin/dashboard"), { timeout: 8000 });
    expect(await screen.findByRole("heading", { name: "platform dashboard" }, { timeout: 8000 })).toBeInTheDocument();
  }, 20000);

  it.each(["org_admin", "host", "viewer"])("still opens for a member with the %s role", async (role) => {
    openAs(role, "/organization/dashboard");
    expect(await screen.findByRole("heading", { name: "organization dashboard" }, { timeout: 8000 })).toBeInTheDocument();
    expect(window.location.pathname).toBe("/organization/dashboard");
  }, 20000);
});
