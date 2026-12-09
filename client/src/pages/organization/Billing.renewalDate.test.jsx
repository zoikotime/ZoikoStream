// Plan, usage & billing: a renewal date is shown only while it is still ahead (bug #11).
//
// ── THE BUG ─────────────────────────────────────────────────────────────────────────────
// On Dec 5, 2026 an active Business plan ($249/month, billed monthly) read:
//
//     Renews on Nov 14, 2026
//
// That date was 21 days in the past. The card printed `current_period_end` under "Renews on"
// for every non-trial status. That column is Stripe's period boundary, and it moves forward
// only when the renewal webhook is applied, so a missed delivery froze it. Past-due and
// cancelled plans read "Renews on" too.
//
// ── THE CONTRACT ────────────────────────────────────────────────────────────────────────
// The backend sends `entitlements.renewal = { state, date }`, judged by its own clock
// (services/org.subscription_renewal). The card says exactly that and computes no date. For
// `renewal_pending` it also asks the existing read-only sync endpoint, once, to re-read Stripe's
// own period end.
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../api", () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  errMsg: (e) => e?.message ?? "Something went wrong",
  transportMessage: () => null,
  diagnoseLoadError: () => "Couldn't load billing information.",
}));
vi.mock("../../ui/Toast", () => ({ notify: { success: vi.fn(), error: vi.fn() } }));

import api from "../../api";
import { ThemeProvider } from "../../theme/ThemeContext";
import OrganizationBilling from "./Billing";
import { renewalStatus } from "./planPresentation";

const PLANS = [
  { id: "p-dev", slug: "developer", name: "Developer", pricing_state: "PUBLISHED",
    price_monthly: 49, features: [], billing_intervals: ["monthly"], self_service: true },
  { id: "p-biz", slug: "business", name: "Business", pricing_state: "PUBLISHED",
    price_monthly: 249, features: [], billing_intervals: ["monthly"], self_service: true },
];

const NOV_14 = "2026-11-14T09:00:00Z";     // the stale boundary on the report
const DEC_14 = "2026-12-14T09:00:00Z";     // where Stripe actually moved it

// The reported tenant, as the overview now describes it.
const REPORTED = {
  plan: "Business", plan_slug: "business", status: "active", billing_interval: "monthly",
  checkout_locked: true, subscription_plan_slug: "business", subscription_status: "active",
  trial_ends_at: null, current_period_end: NOV_14,
  renewal: { state: "renewal_pending", date: NOV_14 },
  pending_plan_slug: null, pending_plan_name: null, plan_change_effective_at: null, items: [],
};
const RENEWED = { ...REPORTED, current_period_end: DEC_14,
                  renewal: { state: "renews", date: DEC_14 } };

const syncCalls = () => api.post.mock.calls.filter(([u]) => u === "/organization/billing/sync");
const renewalLine = () => screen.queryByTestId("renewal-line");

/** `overviews` is served in order: the first load, then each re-read. */
async function mount(overviews, { sync } = {}) {
  const queue = [...overviews];
  api.get.mockImplementation((url) => {
    if (url === "/organization/overview") {
      const entitlements = queue.length > 1 ? queue.shift() : queue[0];
      return Promise.resolve({ data: { organization: { name: "Northwind" }, entitlements } });
    }
    if (url === "/organization/plans") return Promise.resolve({ data: PLANS });
    return Promise.reject(new Error(`unexpected GET ${url}`));
  });
  api.post.mockImplementation((url) => (url === "/organization/billing/sync"
    ? (sync ? sync() : Promise.resolve({ data: { synced: false, outcome: "not_needed" } }))
    : Promise.resolve({ data: {} })));
  render(
    <MemoryRouter>
      <ThemeProvider>
        <OrganizationBilling />
      </ThemeProvider>
    </MemoryRouter>
  );
  await screen.findByText("Available Plans");
}

let confirmSpy;
beforeEach(() => {
  vi.clearAllMocks();
  window.history.replaceState({}, "", "/organization/billing");
  confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
});
afterEach(() => {
  confirmSpy.mockRestore();
  vi.useRealTimers();
});

describe("the reported case: active monthly plan, period ended Nov 14, viewed later", () => {
  it("never presents the passed date as an upcoming renewal", async () => {
    await mount([REPORTED]);
    expect(screen.queryByText(/Renews/)).not.toBeInTheDocument();
    expect(renewalLine()).toHaveTextContent(
      "Renewal not yet confirmed — billing period ended on Nov 14, 2026");
  });

  it("asks Stripe once for the real period end, and shows it when Stripe answers", async () => {
    await mount([REPORTED, RENEWED],
                { sync: () => Promise.resolve({ data: { synced: true, outcome: "period_refreshed" } }) });
    await waitFor(() => expect(renewalLine()).toHaveTextContent("Renews on Dec 14, 2026"));
    expect(syncCalls()).toHaveLength(1);
  });

  it("keeps saying the renewal is unconfirmed when Stripe cannot be read, with no banner", async () => {
    await mount([REPORTED], { sync: () => Promise.reject(new Error("Network Error")) });
    await waitFor(() => expect(syncCalls()).toHaveLength(1));
    expect(renewalLine()).toHaveTextContent(/Renewal not yet confirmed/);
    expect(screen.queryByText(/Network Error/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Renews/)).not.toBeInTheDocument();
  });

  it("invents nothing when Stripe reports the same date", async () => {
    await mount([REPORTED],
                { sync: () => Promise.resolve({ data: { synced: false, outcome: "current" } }) });
    await waitFor(() => expect(syncCalls()).toHaveLength(1));
    // No re-read was triggered by an answer that changed nothing.
    expect(api.get.mock.calls.filter(([u]) => u === "/organization/overview")).toHaveLength(1);
    expect(renewalLine()).toHaveTextContent(/billing period ended on Nov 14, 2026/);
  });

  it("follows the server's judgement, not the browser clock", async () => {
    // A browser clock set before Nov 14 must not turn the server's "pending" back into "renews".
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-11-01T00:00:00Z"));
    await mount([REPORTED]);
    expect(renewalLine()).toHaveTextContent(/Renewal not yet confirmed/);
  });

  it("does not quote the passed date when scheduling a downgrade", async () => {
    await mount([REPORTED]);
    const card = screen.getByText("Developer", { selector: "p" }).closest("div.flex.flex-col");
    await userEvent.click(within(card).getByRole("button"));
    const asked = confirmSpy.mock.calls[0][0];
    expect(asked).toMatch(/at the end of your current billing period/);
    expect(asked).not.toMatch(/Nov 14/);
  });
});

describe("an upcoming renewal", () => {
  it("reads Renews on, and Stripe is not asked", async () => {
    await mount([RENEWED]);
    expect(renewalLine()).toHaveTextContent("Renews on Dec 14, 2026");
    expect(syncCalls()).toHaveLength(0);
  });

  it("is still the date quoted for a scheduled downgrade", async () => {
    await mount([RENEWED]);
    const card = screen.getByText("Developer", { selector: "p" }).closest("div.flex.flex-col");
    await userEvent.click(within(card).getByRole("button"));
    expect(confirmSpy.mock.calls[0][0]).toMatch(/on Dec 14, 2026/);
  });
});

describe("states that do not renew say so", () => {
  const NO_PLAN = { ...REPORTED, plan: null, plan_slug: null, status: null,
                    checkout_locked: false, current_period_end: null };

  it("past due: the payment is past due, and no date is promised", async () => {
    await mount([{ ...REPORTED, status: "past_due", current_period_end: DEC_14,
                   renewal: { state: "past_due", date: null } }]);
    expect(renewalLine()).toHaveTextContent(/^\s*Payment past due\s*$/);
    expect(screen.queryByText(/Renews/)).not.toBeInTheDocument();
    expect(syncCalls()).toHaveLength(0);
  });

  it("cancelled: says when it was cancelled, never a renewal", async () => {
    await mount([{ ...NO_PLAN, subscription_status: "canceled",
                   renewal: { state: "canceled", date: NOV_14 } }]);
    expect(screen.getByText("No plan")).toBeInTheDocument();
    expect(renewalLine()).toHaveTextContent("Subscription cancelled on Nov 14, 2026");
    expect(screen.queryByText(/Renews/)).not.toBeInTheDocument();
  });

  it("expired: says it expired, never a renewal", async () => {
    await mount([{ ...NO_PLAN, subscription_status: "trial_expired",
                   renewal: { state: "expired", date: NOV_14 } }]);
    expect(renewalLine()).toHaveTextContent("Subscription expired on Nov 14, 2026");
    expect(screen.queryByText(/Renews/)).not.toBeInTheDocument();
  });

  it("missing renewal information: says the date is unavailable", async () => {
    await mount([{ ...REPORTED, current_period_end: null,
                   renewal: { state: "unknown", date: null } }]);
    expect(renewalLine()).toHaveTextContent("Renewal date unavailable");
    expect(screen.queryByText(/Renews on/)).not.toBeInTheDocument();
    expect(syncCalls()).toHaveLength(0);
  });

  it("no subscription at all: no renewal line", async () => {
    await mount([{ ...NO_PLAN, subscription_status: null,
                   renewal: { state: "none", date: null } }]);
    expect(renewalLine()).not.toBeInTheDocument();
  });
});

describe("renewalStatus without a server answer (an older backend)", () => {
  const NOW = new Date("2026-12-05T12:00:00Z");
  const at = (ent) => renewalStatus(ent, NOW);

  it("follows the same rules: a passed boundary is pending, never renews", () => {
    expect(at({ status: "active", current_period_end: NOV_14 }))
      .toEqual({ state: "renewal_pending", date: NOV_14 });
    expect(at({ status: "active", current_period_end: DEC_14 }))
      .toEqual({ state: "renews", date: DEC_14 });
    expect(at({ status: "active", current_period_end: NOW.toISOString() }).state)
      .toBe("renewal_pending");
  });

  it("states without a renewal never borrow the period end", () => {
    expect(at({ status: "past_due", current_period_end: DEC_14 }))
      .toEqual({ state: "past_due", date: null });
    expect(at({ status: "canceled", current_period_end: DEC_14 }).state).toBe("canceled");
    expect(at({ status: "cancelled", current_period_end: DEC_14 }).state).toBe("canceled");
    expect(at({ status: "trial_expired", trial_ends_at: NOV_14 }))
      .toEqual({ state: "expired", date: NOV_14 });
    expect(at({ status: "suspended", current_period_end: DEC_14 }).state).toBe("suspended");
    expect(at({ status: "active", current_period_end: null }))
      .toEqual({ state: "unknown", date: null });
    expect(at({ status: "active", current_period_end: "not a date" }).state).toBe("unknown");
    expect(at({ status: null })).toEqual({ state: "none", date: null });
  });

  it("the server's answer always wins when present", () => {
    expect(at({ status: "active", current_period_end: DEC_14,
                renewal: { state: "renewal_pending", date: NOV_14 } }))
      .toEqual({ state: "renewal_pending", date: NOV_14 });
  });
});
