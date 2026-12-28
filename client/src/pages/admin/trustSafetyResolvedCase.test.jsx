// Trust & Safety: a resolved case is read-only, and reopening it is a deliberate act.
//
// Reported: after resolving a case, the Status and Severity dropdowns in its drawer were still
// editable and its row still said "Open". The server refuses the change now (see
// server/test_incident_resolved_lock.py); this is the console telling the operator the same.
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

vi.mock("../../api", () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  errMsg: (e) => e?.response?.data?.detail ?? e?.message ?? "failed",
  diagnoseLoadError: (e) => e?.message ?? "failed to load",
  AUTH_EXPIRED_EVENT: "zoiko:auth-expired",
}));
vi.mock("../../auth/AuthContext", () => ({
  useAuth: () => ({ user: { id: "u-me", full_name: "Ada Ops", role: "super_admin" }, logout: vi.fn() }),
}));
vi.mock("../../ui/Toast", () => ({ notify: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }));

import api from "../../api";
import { ThemeProvider } from "../../theme/ThemeContext";
import { notify } from "../../ui/Toast";
import Security from "./Security";

const RESOLVED = {
  id: "c1", ref: "INC-1", title: "server issue", status: "resolved", severity: "sev3",
  started_at: "2026-12-24T14:07:43Z", resolved_at: "2026-12-24T14:07:54Z",
};
const ACTIVE = {
  id: "c2", ref: "INC-2", title: "login abuse", status: "investigating", severity: "sev2",
  started_at: "2026-12-24T13:00:00Z", resolved_at: null,
};

// A small stand-in for the server: what a write returns is what the next read serves.
let cases;
const save = (id, fields) => {
  cases = cases.map((c) => (c.id === id ? { ...c, ...fields } : c));
  return Promise.resolve({ data: cases.find((c) => c.id === id) });
};

beforeEach(() => {
  vi.clearAllMocks();
  cases = [RESOLVED, ACTIVE];
  vi.mocked(api.get).mockImplementation((url, { params } = {}) => {
    if (!url.includes("/admin/incidents")) return Promise.resolve({ data: { items: [], total: 0 } });
    const one = cases.find((c) => url === `/admin/incidents/${c.id}`);
    if (one) return Promise.resolve({ data: one });
    const items = cases.filter((c) => !params?.status || c.status === params.status);
    return Promise.resolve({ data: { items, total: items.length } });
  });
  vi.mocked(api.patch).mockImplementation((url, fields) =>
    save(url.split("/").pop(), { ...fields, resolved_at: fields.status === "resolved" ? "2026-12-24T15:00:00Z" : null }));
  vi.mocked(api.post).mockImplementation((url) => save(url.split("/").at(-2), { status: "open", resolved_at: null }));
});

const show = async () => {
  render(<ThemeProvider><MemoryRouter><Security /></MemoryRouter></ThemeProvider>);
  await screen.findByText("server issue");
};
const row = (title) => screen.getByText(title, { selector: "td p" }).closest("tr");
const openCase = async (title) => {
  fireEvent.click(within(row(title)).getByRole("button"));
  return screen.findByRole("dialog", { name: title });
};
const statusField = () => screen.getByLabelText("Status");
const severityField = () => screen.getByLabelText("Severity");
const confirmation = () => screen.findByRole("dialog", { name: /reopen this case/i });

describe("the row action", () => {
  it("says View for a resolved case and Open for any other", async () => {
    await show();
    expect(within(row("server issue")).getByRole("button")).toHaveTextContent(/^View$/);
    expect(within(row("server issue")).getByRole("button", { name: "View case server issue" })).toBeInTheDocument();
    expect(within(row("login abuse")).getByRole("button")).toHaveTextContent(/^Open$/);
  });
});

describe("a resolved case", () => {
  it("locks status and severity and says why", async () => {
    await show();
    await openCase("server issue");
    expect(statusField()).toBeDisabled();
    expect(severityField()).toBeDisabled();
    expect(statusField()).toHaveValue("resolved");
    expect(screen.getByText(/status and severity are locked/i)).toBeInTheDocument();
  });

  it("leaves an unresolved case editable, with nothing to reopen", async () => {
    await show();
    await openCase("login abuse");
    expect(statusField()).toBeEnabled();
    expect(severityField()).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Reopen case" })).toBeNull();
    fireEvent.change(severityField(), { target: { value: "sev1" } });
    await waitFor(() => expect(api.patch).toHaveBeenCalledWith("/admin/incidents/c2", { severity: "sev1" }));
  });

  it("locks as soon as it is resolved in the open drawer", async () => {
    await show();
    await openCase("login abuse");
    fireEvent.change(statusField(), { target: { value: "resolved" } });
    await waitFor(() => expect(notify.success).toHaveBeenCalled());
    await waitFor(() => expect(statusField()).toBeDisabled());
    expect(severityField()).toBeDisabled();
    await waitFor(() => expect(within(row("login abuse")).getByRole("button", { hidden: true })).toHaveTextContent("View"));
  });

  it("locks it even when the status filter then drops it from the list", async () => {
    // Filtered to "investigating", the resolved case is no longer in what the server returns.
    // The drawer used to fall back to the row as it was clicked: still active, still editable.
    await show();
    fireEvent.change(screen.getByLabelText("Filter by status"), { target: { value: "investigating" } });
    await openCase("login abuse");
    fireEvent.change(statusField(), { target: { value: "resolved" } });
    await waitFor(() => expect(screen.queryByText("login abuse", { selector: "td p" })).toBeNull());
    expect(statusField()).toHaveValue("resolved");
    expect(statusField()).toBeDisabled();
    expect(severityField()).toBeDisabled();
  });
});

describe("reopening", () => {
  it("asks first, and cancelling changes nothing", async () => {
    await show();
    await openCase("server issue");
    fireEvent.click(screen.getByRole("button", { name: "Reopen case" }));
    const dialog = await confirmation();
    expect(api.post).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: /reopen this case/i })).toBeNull());
    expect(api.post).not.toHaveBeenCalled();
    expect(statusField()).toBeDisabled();
  });

  it("Escape closes the question and leaves the case open behind it", async () => {
    // The page re-renders every second, which used to lift the drawer above its own dialog.
    await show();
    await openCase("server issue");
    fireEvent.click(screen.getByRole("button", { name: "Reopen case" }));
    await confirmation();
    await act(() => new Promise((r) => setTimeout(r, 1200)));
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: /reopen this case/i })).toBeNull());
    expect(screen.getByRole("dialog", { name: "server issue" })).toBeInTheDocument();
    expect(api.post).not.toHaveBeenCalled();
  });

  it("reopens on confirmation, records the reason, and unlocks the case", async () => {
    await show();
    await openCase("server issue");
    fireEvent.click(screen.getByRole("button", { name: "Reopen case" }));
    const dialog = await confirmation();
    fireEvent.change(within(dialog).getByLabelText(/reason/i), { target: { value: "  It came back " } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Reopen case" }));

    await waitFor(() => expect(api.post).toHaveBeenCalledWith("/admin/incidents/c1/reopen", { reason: "It came back" }));
    await waitFor(() => expect(statusField()).toBeEnabled());
    expect(statusField()).toHaveValue("open");
    expect(api.patch).not.toHaveBeenCalled();
    await waitFor(() => expect(within(row("server issue")).getByRole("button", { hidden: true })).toHaveTextContent("Open"));
  });
});

describe("when somebody else got there first", () => {
  const REFUSAL = "This case is resolved. Reopen it before changing it.";
  const refuseNextEdit = () => vi.mocked(api.patch).mockRejectedValueOnce({ response: { status: 409, data: { detail: REFUSAL } } });
  const resolvedElsewhere = (id = "c2") => save(id, { status: "resolved", resolved_at: "2026-12-24T15:00:00Z" });
  const nextRefresh = () => act(() => vi.advanceTimersByTimeAsync(30000));
  const settle = () => act(() => vi.advanceTimersByTimeAsync(0));

  // Holds back every read whose URL matches, answering each with the data as it was when it was
  // asked for — what a slow request really brings back. Returns the held reads, oldest first.
  const hold = (matches) => {
    const held = [];
    const answer = vi.mocked(api.get).getMockImplementation();
    vi.mocked(api.get).mockImplementation((url, options) => {
      const reply = answer(url, options);
      return matches(url) ? new Promise((resolve) => { held.push(() => resolve(reply)); }) : reply;
    });
    return { held, stop: () => vi.mocked(api.get).mockImplementation(answer) };
  };
  const oneCase = (url) => /^\/admin\/incidents\/c\d$/.test(url);

  const expectLocked = () => {
    expect(statusField()).toHaveValue("resolved");
    expect(statusField()).toBeDisabled();
    expect(severityField()).toBeDisabled();
    expect(screen.getByText(/status and severity are locked/i)).toBeInTheDocument();
  };

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    cases = [RESOLVED, { ...ACTIVE, status: "open" }];
  });
  afterEach(() => vi.useRealTimers());

  // The list the server sends for "open" has no resolved case in it, so the list alone can never
  // say that the case on screen has been resolved.
  const showOpenCasesOnly = async () => {
    await show();
    fireEvent.change(screen.getByLabelText("Filter by status"), { target: { value: "open" } });
    await nextRefresh();
    expect(screen.queryByText("server issue", { selector: "td p" })).toBeNull();
  };

  it("shows the server's refusal and picks up the case as it now is", async () => {
    await show();
    await openCase("login abuse");
    await settle();
    resolvedElsewhere();
    refuseNextEdit();
    fireEvent.change(severityField(), { target: { value: "sev1" } });
    await waitFor(() => expect(notify.error).toHaveBeenCalledWith(REFUSAL));
    await waitFor(() => expect(statusField()).toBeDisabled());
    expect(severityField()).toHaveValue("sev2");
  });

  it("locks the open case at the next refresh, filtered to open", async () => {
    await showOpenCasesOnly();
    await openCase("login abuse");
    await settle();
    expect(statusField()).toBeEnabled();

    resolvedElsewhere();
    await nextRefresh();

    expect(screen.queryByText("login abuse", { selector: "td p" })).toBeNull();
    expectLocked();
    expect(api.patch).not.toHaveBeenCalled();
  });

  it("locks the open case when an edit is refused, filtered to open", async () => {
    await showOpenCasesOnly();
    await openCase("login abuse");
    await settle();

    resolvedElsewhere();
    refuseNextEdit();
    fireEvent.change(severityField(), { target: { value: "sev1" } });

    await waitFor(expectLocked);
    expect(notify.error).toHaveBeenCalledWith(REFUSAL);
    expect(severityField()).toHaveValue("sev2");
    expect(api.patch).toHaveBeenCalledTimes(1);
  });

  it("locks on opening a row the list has not caught up with", async () => {
    await showOpenCasesOnly();
    resolvedElsewhere();
    await openCase("login abuse");
    await waitFor(expectLocked);
  });

  it("still asks before reopening a case it found resolved", async () => {
    await showOpenCasesOnly();
    resolvedElsewhere();
    await openCase("login abuse");
    fireEvent.click(await screen.findByRole("button", { name: "Reopen case" }));
    const dialog = await confirmation();
    expect(api.post).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Reopen case" }));
    await waitFor(() => expect(api.post).toHaveBeenCalledWith("/admin/incidents/c2/reopen", { reason: null }));
    await waitFor(() => expect(statusField()).toBeEnabled());
  });

  it("unlocks a case someone else reopened, filtered to resolved", async () => {
    await show();
    fireEvent.change(screen.getByLabelText("Filter by status"), { target: { value: "resolved" } });
    await nextRefresh();
    await openCase("server issue");
    await settle();
    expectLocked();
    save("c1", { status: "open", resolved_at: null });
    await nextRefresh();
    expect(statusField()).toHaveValue("open");
    expect(statusField()).toBeEnabled();
  });

  it("stays locked when an answer from before the resolution arrives late", async () => {
    await show();
    await openCase("login abuse");
    await settle();

    // A refresh asks for the list and the case while it is still open, and both are slow.
    const slow = hold((url) => url.includes("/admin/incidents"));
    await nextRefresh();
    expect(slow.held).toHaveLength(2);
    slow.stop();
    fireEvent.change(statusField(), { target: { value: "resolved" } });
    await waitFor(expectLocked);

    slow.held.forEach((release) => release());
    await settle();
    expectLocked();
  });

  it("stays locked when two refreshes answer in the wrong order", async () => {
    await showOpenCasesOnly();
    await openCase("login abuse");
    await settle();

    const slow = hold(oneCase);
    await nextRefresh();                // asked while the case is open
    resolvedElsewhere();
    await nextRefresh();                // asked after it was resolved
    expect(slow.held).toHaveLength(2);
    slow.held[1]();
    await settle();
    expectLocked();
    slow.held[0]();
    await settle();
    expectLocked();
  });

  it("never shows one case's answer in another's drawer, or reopens a closed one", async () => {
    await show();
    const slow = hold(oneCase);
    await openCase("server issue");
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    slow.held[0]();
    await settle();
    expect(screen.queryByRole("dialog")).toBeNull();

    await openCase("server issue");
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await openCase("login abuse");
    slow.held[1]();
    await settle();
    expect(screen.getByRole("dialog", { name: "login abuse" })).toBeInTheDocument();
    expect(statusField()).toHaveValue("open");
  });

  it("does not bring back a case whose refusal arrives after another was opened", async () => {
    await show();
    await openCase("login abuse");
    await settle();
    let refuse;
    vi.mocked(api.patch).mockImplementationOnce(() => new Promise((_, reject) => { refuse = reject; }));
    fireEvent.change(severityField(), { target: { value: "sev1" } });
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await openCase("server issue");
    await settle();

    refuse({ response: { status: 409, data: { detail: REFUSAL } } });
    await waitFor(() => expect(notify.error).toHaveBeenCalledWith(REFUSAL));
    await settle();
    expect(screen.getByRole("dialog", { name: "server issue" })).toBeInTheDocument();
    expectLocked();
  });

  it("keeps the case on screen when it cannot be re-read, and asks again", async () => {
    await show();
    const answer = vi.mocked(api.get).getMockImplementation();
    vi.mocked(api.get).mockImplementation((url, options) =>
      (oneCase(url) ? Promise.reject(new Error("offline")) : answer(url, options)));
    await openCase("login abuse");
    await settle();
    expect(statusField()).toHaveValue("open");

    vi.mocked(api.get).mockImplementation(answer);
    resolvedElsewhere();
    await nextRefresh();
    expectLocked();
  });
});
