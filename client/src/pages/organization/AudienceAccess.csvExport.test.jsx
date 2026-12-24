// Organization > Audience & access > Export (audience-access.csv), checked as the CSV TEXT a
// spreadsheet opens: the real toCsv runs, only the browser download is replaced.
//
// ── Bug report #8 ──────────────────────────────────────────────────────────────────────
// "rows without a fixed numeric seat limit leave the Capacity column completely blank."
// Expected: "Uncapped events should explicitly populate the Capacity column with Unlimited
// or N/A so exported spreadsheets are unambiguous." The column was `r.limit ?? ""`. It now
// says "Unlimited", the product's own word for a null limit (Plan, usage & billing). N/A
// would read as "not known", which is the ambiguity the report is about.
//
// ── Bug report #9 ──────────────────────────────────────────────────────────────────────
// "The Audience & access CSV export outputs raw ISO 8601 UTC timestamps
// (2026-12-24T05:00:00Z) without converting them to the event's local timezone." Expected:
// "Exported date/time columns should either format timestamps in the organization's
// configured timezone or explicitly label the header with (UTC)." The header now says
// "Starts (UTC)", as Event Preparation's "Starts (UTC)" and Recordings' "Captured (UTC)" do,
// and the value is normalised to UTC so the label is true whatever offset the API sends.
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.setConfig({ testTimeout: 30000 });

vi.mock("../../api", () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  errMsg: (e) => e?.message ?? "Something went wrong.",
}));
vi.mock("../../ui/Toast", () => ({ notify: { error: vi.fn(), success: vi.fn(), alert: vi.fn() } }));

let exported = null;
vi.mock("../../utils/export", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    downloadCsv: (filename, rows, columns) => { exported = { filename, csv: real.toCsv(rows, columns) }; },
  };
});

import api from "../../api";
import { ThemeProvider } from "../../theme/ThemeContext";
import AudienceAccess from "./AudienceAccess";

const EVENTS = [
  // The reported row: the uncapped Q4 launch at 11:00 IST, which the API sends as 05:00Z.
  { id: "q4", title: "Q4 product launch", status: "scheduled", visibility: "public",
    registration_required: true, registration_limit: null, registered_count: 2,
    start_time: "2026-12-24T05:00:00Z" },
  { id: "cap", title: "Capped webinar", status: "published", visibility: "private",
    registration_required: true, registration_limit: 50, registered_count: 12,
    start_time: "2026-12-20T09:30:00Z" },
  // A zero limit is a real limit (no seats), not "no limit".
  { id: "zero", title: "Closed briefing", status: "published", visibility: "unlisted",
    registration_required: true, registration_limit: 0, registered_count: 0,
    start_time: "2026-12-18T10:00:00.000Z" },
  // An offset the API might send: the "(UTC)" column must still hold UTC.
  { id: "ofs", title: "Offset start", status: "draft", visibility: "public",
    registration_required: false, registration_limit: null, registered_count: 0,
    start_time: "2026-12-24T11:00:00+05:30" },
  // Not scheduled yet: there is no time to state, in any zone.
  // Open to anyone, but one viewer gave their name on the watch page (Dec 23 report, #6).
  { id: "open", title: "Open house", status: "ended", visibility: "public",
    registration_required: false, registration_limit: null, registered_count: 1,
    start_time: "2026-12-16T10:00:00Z" },
  { id: "tbd", title: "Date to be confirmed", status: "draft", visibility: "public",
    registration_required: false, registration_limit: 25, registered_count: 0,
    start_time: null },
];

const serve = () => {
  vi.mocked(api.get).mockImplementation((url, cfg) => {
    if (url === "/events") return Promise.resolve({ data: { items: EVENTS, total: EVENTS.length } });
    if (url === "/organization/audience-summary") {
      return Promise.resolve({ data: { range: cfg?.params?.range, events: 5, registration_required: 3,
        registrations: 14, at_capacity: 0, events_with_capacity: 3 } });
    }
    return Promise.resolve({ data: {} });
  });
};

const parse = (csv) => csv.split("\n").map((line) => line.split(","));

async function exportCsv() {
  const u = userEvent.setup();
  render(
    <ThemeProvider>
      <MemoryRouter><AudienceAccess /></MemoryRouter>
    </ThemeProvider>,
  );
  const table = within((await screen.findByRole("heading", { name: "Access by event" })).closest("section"));
  await table.findByText("Q4 product launch");
  await u.click(screen.getByRole("button", { name: /export/i }));
  await waitFor(() => expect(exported).not.toBeNull());
  const [header, ...lines] = parse(exported.csv);
  const byTitle = Object.fromEntries(lines.map((cells) => [cells[0], Object.fromEntries(header.map((h, i) => [h, cells[i]]))]));
  return { header, byTitle };
}

beforeEach(() => {
  vi.clearAllMocks();
  exported = null;
  serve();
});

describe("bug #8: the Capacity column of an uncapped event", () => {
  it("says Unlimited instead of leaving the cell blank", async () => {
    const { byTitle } = await exportCsv();
    // THE BUG: "".
    expect(byTitle["Q4 product launch"].Capacity).toBe("Unlimited");
    expect(byTitle["Offset start"].Capacity).toBe("Unlimited");
  });

  it("leaves no Capacity cell empty", async () => {
    const { byTitle } = await exportCsv();
    expect(Object.values(byTitle).map((r) => r.Capacity)).not.toContain("");
  });

  it("still exports a capped event's number, and a zero limit as 0", async () => {
    const { byTitle } = await exportCsv();
    expect(byTitle["Capped webinar"].Capacity).toBe("50");
    expect(byTitle["Closed briefing"].Capacity).toBe("0");      // no seats, not "no limit"
    expect(byTitle["Date to be confirmed"].Capacity).toBe("25");
  });
});

describe("bug #9: the start time column", () => {
  it("is labelled (UTC) in the header", async () => {
    const { header } = await exportCsv();
    // THE BUG: "Starts", a bare ISO stamp with nothing saying which clock it is on.
    expect(header).toContain("Starts (UTC)");
    expect(header).not.toContain("Starts");
  });

  it("holds the reported launch as its UTC instant", async () => {
    const { byTitle } = await exportCsv();
    expect(byTitle["Q4 product launch"]["Starts (UTC)"]).toBe("2026-12-24T05:00:00Z");
    expect(byTitle["Closed briefing"]["Starts (UTC)"]).toBe("2026-12-18T10:00:00Z");
  });

  it("converts any other offset to UTC, so the label is always true", async () => {
    const { byTitle } = await exportCsv();
    expect(byTitle["Offset start"]["Starts (UTC)"]).toBe("2026-12-24T05:30:00Z");
  });

  it("leaves an unscheduled event's time empty", async () => {
    const { byTitle } = await exportCsv();
    expect(byTitle["Date to be confirmed"]["Starts (UTC)"]).toBe("");
  });
});

describe("Dec 23 report #6: registrations of an event that asks for none", () => {
  it("exports 0 registered and names the sign-in for what it is", async () => {
    const { byTitle } = await exportCsv();
    // THE BUG: "Registration required: no" beside "Registered: 1".
    expect(byTitle["Open house"]).toMatchObject({
      "Registration required": "no", Registered: "0", "Viewer check-ins and invites": "1" });
  });

  it("counts everyone in exactly one of the two columns", async () => {
    const { byTitle } = await exportCsv();
    for (const ev of EVENTS) {
      const row = byTitle[ev.title];
      expect(Number(row.Registered) + Number(row["Viewer check-ins and invites"])).toBe(ev.registered_count);
    }
  });

  it("says the same thing on the page", async () => {
    await exportCsv();
    const table = screen.getByRole("table");
    const row = (title) => within(table).getByText(title).closest("tr");
    expect(row("Open house")).toHaveTextContent("check-ins / invites");
    expect(row("Capped webinar")).not.toHaveTextContent("check-ins / invites");
  });
});

describe("the rest of the export is unchanged", () => {
  it("keeps the file name, column order and the other columns' values", async () => {
    const { header, byTitle } = await exportCsv();
    expect(exported.filename).toBe("audience-access.csv");
    expect(header).toEqual(["Event", "Starts (UTC)", "Visibility", "Registration required", "Registered", "Viewer check-ins and invites", "Capacity"]);
    expect(byTitle["Q4 product launch"]).toMatchObject({ Registered: "2", "Registration required": "yes" });
    expect(byTitle["Capped webinar"]).toMatchObject({ Registered: "12", "Registration required": "yes" });
  });
});
