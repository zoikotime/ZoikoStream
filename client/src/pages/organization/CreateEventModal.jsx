import { useId, useState } from "react";
import { FiGlobe, FiLock, FiEyeOff } from "react-icons/fi";
import { cx } from "../../ui/tokens";
import Modal from "../../ui/Modal";
import { ConsoleButton as Button } from "../../ui/Button";
import Dropdown from "../../ui/Dropdown";
import TimeField from "../../ui/TimeField";
import { Input, Textarea, Label, Switch } from "../../ui/forms";
import TimezonePicker from "../../components/organization/TimezonePicker";
import { notify } from "../../ui/Toast";
import api, { errMsg } from "../../api";
import MemberPicker from "./MemberPicker";
import { useAuth } from "../../auth/AuthContext";
import { EVENT_CONSOLES } from "../../auth/destination";
import { isValidTimezone, zonedTimeToUtc, toZonedISO } from "../../data/timezones";

// Category is free-form on the server (`EventCreate.category` is `str | None`, max_length=100
// — no enum, no DB constraint), so this list is purely the UI's menu and can grow without a
// migration. It classifies the event; it does not configure it.

const CATEGORIES = [
  "Webinar",
  "Conference",
  "Corporate Event",
  "Product Launch",
  "Workshop / Training",
  "Entertainment",
  "Sports",
  "Wedding / Celebration",
  "Funeral / Memorial",
  "Community / Charity",
  "Other",
];
// A listbox, not a native <select>: the browser draws a select's option list outside the page,
// so over this dark dialog it opened as a bare white panel before its options appeared, and no
// style of ours reaches it (ui/Dropdown, variant "field").
const CATEGORY_OPTIONS = CATEGORIES.map((c) => ({ value: c, label: c }));
// Timezone list lives in data/timezones.js — the option VALUE stays an IANA identifier
// (which is what the API stores and what Intl.DateTimeFormat needs) while the label reads
// as the abbreviation people actually schedule by.

// Matches the backend Visibility enum (public | private | unlisted).
const VISIBILITY = [
  { value: "public", label: "Public", desc: "Anyone with the link can watch", icon: FiGlobe },
  { value: "unlisted", label: "Unlisted", desc: "Only people with the link", icon: FiEyeOff },
  { value: "private", label: "Private", desc: "Only invited people can watch", icon: FiLock },
];

const FEATURES = [
  { key: "chat_enabled", label: "Enable Chat" },
  { key: "polls_enabled", label: "Enable Polls" },
  { key: "qa_enabled", label: "Enable Q&A" },
  { key: "recording_enabled", label: "Enable Recording" },
];

const EMPTY = {
  title: "",
  description: "",
  category: CATEGORIES[0],
  date: "",
  start: "",
  end: "",
  timezone: "UTC",
  visibility: "public",
  chat_enabled: false,
  polls_enabled: false,
  qa_enabled: false,
  recording_enabled: true,
};

const INVALID_DATE = "Enter a complete, valid date.";

function Section({ title, children }) {
  return (
    <section className="border-b border-slate-100 py-5 first:pt-0 last:border-0 dark:border-slate-800">
      <h3 className="mb-4 text-[11px] font-semibold uppercase tracking-wider text-slate-400">{title}</h3>
      {children}
    </section>
  );
}



// The host console's route, from the one place that defines it.
const HOST_CONSOLE = EVENT_CONSOLES.find((c) => c.capability === "can_host").path;

/**
 * Claim a tab NOW, to be pointed somewhere once the server has answered.
 *
 * Chrome only honours window.open while the click that triggered it still holds transient
 * activation. The event create and the host assignment below are both awaited, and by the
 * time they resolve that activation is normally gone — so opening the console *after* them
 * is silently blocked, intermittently, depending on how fast the network was. Claiming the
 * tab inside the click and navigating it later is the only approach that behaves the same
 * way every time.
 *
 * Deliberately NO "noopener" in the feature string: that flag makes window.open return null
 * by design — withholding the handle is precisely what it does — which is incompatible with
 * holding the reference this strategy depends on. The same protection is applied on the next
 * line by severing `opener` on the new window directly, which is the property noopener would
 * have suppressed. The destination is this same app on this same origin in any case.
 *
 * Returns null when the popup was blocked anyway, so the caller can say so rather than
 * promising a tab that never appeared.
 */
function claimTab() {
  try {
    const tab = window.open("", "_blank");
    if (tab) tab.opener = null;
    return tab || null;
  } catch {
    return null;  // popups blocked outright, or window access denied
  }
}

export default function CreateEventModal({ open, onClose, onCreated }) {
  // The signed-in account id from GET /auth/me, which AuthContext is the only writer of.
  // Compared by ID, never by email or name.
  const { user } = useAuth();
  const userId = user?.id;
  const [form, setForm] = useState(EMPTY);
  const [hostIds, setHostIds] = useState(() => new Set());
  const [saving, setSaving] = useState(null); // "draft" | "scheduled" | null
  // A half-typed or impossible date (31-02-2027) leaves the input's value at "" with no
  // change event, so the form would read it as "no date" and a draft would drop it silently.
  // The browser flags that state as validity.badInput; it is read on every key, blur and change.
  const [dateInvalid, setDateInvalid] = useState(false);
  const syncDateValidity = (e) => setDateInvalid(!!e.currentTarget.validity?.badInput);
  const set = (key, value) => setForm((f) => ({ ...f, [key]: value }));
  // Category classifies the event and nothing more. It used to clear chat/polls/Q&A and force
  // visibility to private for Funeral / Memorial, mirroring a server-side clamp; both are
  // retired, so changing the category must leave every other choice exactly as the organiser
  // left it.
  const setCategory = (value) => set("category", value);
  const categoryLabelId = useId();
  const toggleHost = (id) => {
    setHostIds((s) => {
      const next = new Set(s);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  // A Scheduled event has a real, future start (the server refuses anything else); a draft
  // can be saved with neither.
  const startUtc = form.date && form.start ? zonedTimeToUtc(form.date, form.start, form.timezone) : null;
  const endUtc = form.date && form.end ? zonedTimeToUtc(form.date, form.end, form.timezone) : null;
  const now = new Date();

  const scheduleBlocker = !form.title.trim()
    ? "Add a title first"
    : dateInvalid
      ? INVALID_DATE
      : !form.date || !form.start
      ? "Select a start date and time."
      : !isValidTimezone(form.timezone)
        ? "Select a valid timezone."
        : !startUtc || startUtc <= now
          ? "Start time must be in the future."
          : null;
  const canSchedule = !scheduleBlocker;

  const close = () => {
    setForm(EMPTY);
    setDateInvalid(false);
    setHostIds(new Set());
    onClose();
  };

  const submit = async (status) => {
    if (saving) return;

    // Both paths: a draft must not quietly save without the date the organiser typed.
    if (dateInvalid) {
      return notify.error(INVALID_DATE);
    }
    if (status === "scheduled") {
      if (!form.title.trim()) {
        return notify.error("Add a title first");
      }
      if (!form.date || !form.start) {
        return notify.error("Select a start date and time.");
      }
      if (!isValidTimezone(form.timezone)) {
        return notify.error("Select a valid timezone.");
      }
      const sUtc = zonedTimeToUtc(form.date, form.start, form.timezone);
      if (!sUtc || sUtc <= new Date()) {
        return notify.error("Start time must be in the future.");
      }
      if (form.end) {
        const eUtc = zonedTimeToUtc(form.date, form.end, form.timezone);
        if (!eUtc || eUtc <= sUtc) {
          return notify.error("End time must be after the start time.");
        }
      }
    } else if (status === "draft") {
      if (form.start && form.end) {
        const sUtc = form.date ? zonedTimeToUtc(form.date, form.start, form.timezone) : null;
        const eUtc = form.date ? zonedTimeToUtc(form.date, form.end, form.timezone) : null;
        if (sUtc && eUtc && eUtc <= sUtc) {
          return notify.error("End time must be after the start time.");
        }
      }
    }

    const start_time = form.date && form.start ? toZonedISO(form.date, form.start, form.timezone) : null;
    // No end time means none. An empty time will not be converted to midnight.
    const end_time = form.date && form.end ? toZonedISO(form.date, form.end, form.timezone) : null;
    if (start_time && end_time && new Date(end_time) <= new Date(start_time)) {
      return notify.error("End time must be after the start time.");
    }
    // Decided BEFORE any await, from the same state the click saw: scheduled (not a draft)
    // and the signed-in account explicitly on the host list. Nothing else opens a tab.
    const selfHosting = status === "scheduled" && !!userId && hostIds.has(userId);
    // Claimed synchronously, while the click still carries activation. Closed again below
    // if anything fails, so a blocked or abandoned attempt never leaves a blank tab behind.
    const consoleTab = selfHosting ? claimTab() : null;

    setSaving(status);
    try {
      const { data } = await api.post("/events", {
        title: form.title.trim(),
        description: form.description || null,
        category: form.category || null,
        timezone: form.timezone || null,
        start_time,
        end_time,
        visibility: form.visibility,
        // registration_required / registration_limit / expected_audience are deliberately
        // ABSENT rather than sent as hardcoded falsy values. schemas/event.EventCreate
        // declares `registration_required: bool = False` and the other two as optional
        // (`int | None = Field(None, ge=0)`), so omitting them lets the server's own
        // defaults apply — which keeps this a UI change and leaves the API contract alone.
        // All three remain settable through PATCH /events/{id} (EventUpdate accepts them).
        chat_enabled: form.chat_enabled,
        polls_enabled: form.polls_enabled,
        qa_enabled: form.qa_enabled,
        recording_enabled: form.recording_enabled,
        status,
      });
      // Hosts are assigned right after creation (the event needs an id first) — the
      // backend emails each newly-added host, so this alone covers "invite the host".
      // Whose assignment email the server could not send (`email_sent: false` per host). The
      // assignment itself stands either way; this only stops "scheduled" from implying that
      // everyone has been told (BUG-009).
      let unemailed = [];
      if (hostIds.size) {
        try {
          const { data: hosts } = await api.patch(`/events/${data.id}/hosts`, { user_ids: [...hostIds] });
          unemailed = (Array.isArray(hosts) ? hosts : []).filter((h) => h?.email_sent === false);
        } catch (hostError) {
          // The event DOES exist at this point. Saying only "failed" would invite a second
          // Schedule click and a duplicate event, so say exactly what happened, refresh the
          // list so the event is visible, and close — hosts can be added from its page.
          consoleTab?.close();
          notify.error(`"${data.title || "Event"}" was created, but its hosts could not be assigned: ${errMsg(hostError)}`);
          onCreated?.();
          close();
          return;
        }
      }
      // Both awaits are behind us, so the event exists and the creator is really on it.
      // The id comes from the CREATED EVENT in the response, never from local state.
      //
      // This opens a tab; it grants nothing. /host/dashboard resolves access on arrival
      // through the backend (services/moderation.resolve_ctx), so a URL aimed at somebody
      // else's event is refused there exactly as it is today.
      let opened = false;
      if (selfHosting) {
        const hostUrl =
          `${window.location.origin}${HOST_CONSOLE}?event=${encodeURIComponent(data.id)}`;
        if (consoleTab) {
          // replace(), not assignment: the blank entry never becomes a back-button target
          // in the new tab.
          consoleTab.location.replace(hostUrl);
          opened = true;
        } else {
          // The pre-claim was blocked. One direct attempt, which can still succeed when the
          // requests came back fast enough to remain inside the click's activation window.
          // `noopener,noreferrer` is free here because no handle is needed.
          opened = !!window.open(hostUrl, "_blank", "noopener,noreferrer");
        }
      }

      notify.success(
        status === "draft"
          ? "Draft saved"
          : selfHosting && opened
            ? `"${data.title}" scheduled. Producer Console opened in a new tab.`
            : selfHosting
              // Never promise a tab that is not there.
              ? `"${data.title}" scheduled. Allow pop-ups to open the Producer Console.`
              : `"${data.title}" scheduled`
      );
      if (unemailed.length) {
        const who = unemailed.map((h) => h.full_name || h.email).join(", ");
        notify.warning(`${who} ${unemailed.length === 1 ? "is" : "are"} assigned, but the email couldn't be sent. Let them know directly.`);
      }
      // The Organization tab stays where it is: list refreshed, modal closed, no navigation.
      onCreated?.();
      close();
    } catch (e) {
      // Nothing was created, or the host assignment did not stick — so there is nothing to
      // produce. Close the tab we claimed rather than stranding a blank one.
      consoleTab?.close();
      if (!e?.response) {
        // No answer at all: the event MAY have been created before the connection dropped.
        // Say so and refresh the list, so the organiser checks instead of creating it twice.
        notify.error("Network Error — the server did not answer, so we couldn't confirm whether the event was saved. Check the Events list before trying again.");
        onCreated?.();
        return;
      }
      notify.error(errMsg(e, "We couldn't schedule this event. Please try again."));
    } finally {
      setSaving(null);
    }
  };

  return (
    <Modal
      open={open}
      onClose={close}
      title="Create Event"
      className="max-w-2xl"
      footer={
        <>
          <Button variant="secondary" size="sm" onClick={close} disabled={!!saving}>Cancel</Button>
          <Button variant="secondary" size="sm" onClick={() => submit("draft")} loading={saving === "draft"} disabled={!!saving}>
            Save Draft
          </Button>
          <Button
            size="sm"
            onClick={() => submit("scheduled")}
            loading={saving === "scheduled"}
            disabled={!canSchedule || !!saving}
            title={scheduleBlocker || undefined}
          >
            Schedule Event
          </Button>
        </>
      }
    >
      {/* ponytail: media upload has no storage endpoint yet. Speakers are
          assigned from the event page after creation (see AssignPeopleModal) — hosts get
          a picker here too since that's the most common thing to set up-front. */}
      {/* Modal already height-caps its panel and scrolls its body (see ui/Modal), so the
          max-h + overflow that used to be here produced a SECOND scrollbar nested inside the
          first — two tracks, and neither one scrolled the whole form. */}
      <div>
        <Section title="Basic Information">
          <div className="space-y-4">
            <div>
              <Label>Event Title</Label>
              <Input variant="console" value={form.title} onChange={(e) => set("title", e.target.value)} placeholder="e.g. Q3 Product Launch" />
            </div>
            <div>
              <Label>Description</Label>
              <Textarea variant="console" rows={3} value={form.description} onChange={(e) => set("description", e.target.value)} placeholder="What is this event about?" />
            </div>
            <div>
              <Label id={categoryLabelId}>Category</Label>
              <Dropdown variant="field" label="Category" labelId={categoryLabelId}
                value={form.category} onChange={setCategory} options={CATEGORY_OPTIONS} />
            </div>
          </div>
        </Section>

        <Section title="Schedule">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div>
              <Label>Date</Label>
              {/* The browser's value goes into state untouched. A native date input only ever
                  reports "" or a canonical yyyy-mm-dd, and while the year is being typed that is
                  "0002-…", "0020-…", "0202-…". Rewriting it (as this once did, to "2-…") made
                  React write back a string the input rejects, which blanked day and month and
                  sent every later digit into the year.
                  max caps the year at four digits — the API cannot store a later one. */}
              <Input
                variant="console"
                type="date"
                max="9999-12-31"
                value={form.date}
                onChange={(e) => {
                  set("date", e.target.value);
                  syncDateValidity(e);
                }}
                onKeyUp={syncDateValidity}
                onBlur={syncDateValidity}
              />
            </div>
            <div>
              <Label htmlFor="event-timezone">Timezone</Label>
              {/* Searchable, because the list is ~65 zones across eight regions and the plain
                  <select> meant scrolling a list taller than the modal to reach one. The VALUE
                  is unchanged — still the IANA identifier this form already submitted. */}
              <TimezonePicker
                id="event-timezone"
                value={form.timezone}
                onChange={(zone) => set("timezone", zone)}
              />
            </div>
            <div>
              <Label>Start Time</Label>
              <TimeField label="start time" value={form.start} onChange={(v) => set("start", v)} />
            </div>
            <div>
              <Label>End Time</Label>
              <TimeField label="end time" value={form.end} onChange={(v) => set("end", v)} />
            </div>
          </div>
        </Section>

        <Section title="Visibility">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            {VISIBILITY.map(({ value, label: l, desc, icon: Icon }) => {
              const active = form.visibility === value;
              return (
                <button
                  key={value}
                  type="button"
                  onClick={() => set("visibility", value)}
                  className={cx(
                    "flex flex-col items-start gap-1 rounded-lg border p-3 text-left transition",
                    active
                      ? "border-violet-500 bg-violet-50/60 ring-1 ring-violet-500/30 dark:bg-violet-500/10"
                      : "border-slate-200 hover:border-slate-300 dark:border-slate-700 dark:hover:border-slate-600",
                  )}
                >
                  <Icon className={cx("text-lg", active ? "text-violet-600 dark:text-violet-400" : "text-slate-400")} />
                  <span className="text-sm font-medium text-slate-800 dark:text-slate-100">{l}</span>
                  <span className="text-xs text-slate-500 dark:text-slate-400">{desc}</span>
                </button>
              );
            })}
          </div>
        </Section>

        <Section title="Features">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            {FEATURES.map(({ key, label: l }) => (
              <Switch
                key={key}
                accent="violet"
                checked={form[key]}
                onChange={(v) => set(key, v)}
                label={l}
              />
            ))}
          </div>
        </Section>

        <Section title="Hosts">
          <MemberPicker selected={hostIds} onToggle={toggleHost} />
        </Section>
      </div>
    </Modal>
  );
}
