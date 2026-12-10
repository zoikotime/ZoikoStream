"""Inbox previews of notification emails keep their words apart (bug report #5).

── THE BUG ─────────────────────────────────────────────────────────────────────────────
"Automated notification emails lack proper whitespace separation between words and lines
in their plain-text preview snippets, causing words to run together in inbox list views."
Expected: "Plain-text email templates should include clean spacing and line breaks so
inbox previews are legible."

An inbox list shows the hidden preheader and then the start of the message's text, which a
mail client reads out of the HTML the way the DOM does: text nodes joined as they stand.
The HTML builders emitted adjacent elements with nothing between them:

    "".join('<tr><td>' + k + '</td><td>' + v + '</td></tr>' for k, v in rows)
    "".join(f"<p>{line}</p>" for line in lines)

so a fact table read "Event referenceAB12CD34StatusCancelled" and a payment notice read
"was not successful.Reason: card declined". Browsers lay the table out fine, which is why
it only showed in previews. The plain-text parts were already clean (line-joined).

── THE FIX ─────────────────────────────────────────────────────────────────────────────
A newline between adjacent rows, cells and paragraphs in the four builders that joined them
bare: _security_rows_html (shared by the Class A, Organization and LVE layouts),
_commercial_html, _contact_html and _contact_confirmation_html. Whitespace between table
cells and between block paragraphs is not rendered, so the emails look exactly as before.
"""
import inspect
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from unittest.mock import patch

import pytest

import app.email as em

HIDDEN = re.compile(r"display\s*:\s*none", re.I)
VOID = {"br", "img", "hr", "meta", "input", "link"}


class _Inbox(HTMLParser):
    """The text a client builds a preview from: hidden preheader, then visible text nodes."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pre, self.parts, self._stack, self._hidden = [], [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in VOID:
            return
        hidden = bool(HIDDEN.search(dict(attrs).get("style") or ""))
        self._stack.append(hidden)
        self._hidden += hidden

    def handle_endtag(self, tag):
        if tag not in VOID and self._stack:
            self._hidden -= self._stack.pop()

    def handle_data(self, data):
        (self.pre if self._hidden else self.parts).append(data)


def seams(html_body):
    """Every place two words touch across a tag: 'reference|AB12CD34'."""
    p = _Inbox()
    p.feed(html_body or "")
    chunks = [c for c in p.parts if c]
    out = []
    for a, b in zip(chunks, chunks[1:]):
        if not a.strip() or not b.strip() or a[-1].isspace() or b[0].isspace():
            continue
        if re.match(r"[\w.,:;!?)\]]", a[-1]) and re.match(r"[\w(\[]", b[0]):
            out.append(f"{a.strip()[-20:]}|{b.strip()[:20]}")
    return out


def preview(html_body, width=140):
    p = _Inbox()
    p.feed(html_body or "")
    return re.sub(r"\s+", " ", " ".join(p.pre) + " " + "".join(p.parts)).strip()[:width]


class Outbox:
    def __init__(self):
        self.sent = []

    def __call__(self, to, subject, html_body, text_body=None, *, sender=None, reply_to=None):
        self.sent.append({"to": to, "subject": subject, "html": html_body, "text": text_body})
        return True

    @property
    def last(self):
        return self.sent[-1]


@pytest.fixture
def outbox():
    box = Outbox()
    with patch.object(em, "_send", box), patch.object(em.settings, "ENVIRONMENT", "development"):
        yield box


# ── the shared fact table: most notifications ──────────────────────────────────────────

def test_a_fact_table_keeps_each_label_and_value_apart():
    rows = em._security_rows_html([("Event reference", "AB12CD34"), ("Status", "Cancelled")])
    # THE BUG: "Event referenceAB12CD34StatusCancelled".
    assert seams(rows) == []


def test_an_organization_notice_previews_cleanly(outbox):
    em.send_activation_email("ops@example.com", name="Priya", variant="live",
                             event_title="Q4 product launch", reference="AB12CD34",
                             changed_at="24 Dec 2026, 11:00 AM Asia/Kolkata",
                             start_at="24 Dec 2026, 11:00 AM Asia/Kolkata", zone="Asia/Kolkata",
                             local_note="All times are shown in the event's timezone.",
                             event_id="e1", org_name="Acme")
    assert seams(outbox.last["html"]) == []
    assert "Event referenceAB12CD34" not in preview(outbox.last["html"], 10_000)


def test_a_security_notice_previews_cleanly(outbox):
    em.send_new_sign_in_email("user@example.com", signed_in_at="05 Dec 2026, 10:00 AM UTC",
                              authentication_method="Password", device="Chrome on Windows",
                              location="Mumbai, India", session_reference="S-1234")
    assert seams(outbox.last["html"]) == []


def test_an_attendee_cancellation_previews_cleanly(outbox):
    em.send_event_cancelled_email("att@example.com", name="Asha", event_title="Q4 product launch",
                                  org_name="Acme", was_scheduled="24 Dec 2026, 11:00 AM Asia/Kolkata",
                                  zone="Asia/Kolkata (IST, UTC+05:30)",
                                  local_note="All times are shown in the event's timezone.")
    assert seams(outbox.last["html"]) == []


# ── booking and payment notices (their own layout) ────────────────────────────────────

def test_a_failed_payment_keeps_its_sentences_apart(outbox):
    em.send_payment_failed_email("buyer@example.com", "Asha", "Q4 product launch", "249.00", "USD",
                                 "Card declined", "https://zoikostream.example/o/1")
    found = seams(outbox.last["html"])
    # THE BUG: "was not successful.Reason: Card declined" in the inbox list.
    assert found == []
    assert "successful. Reason: Card declined" in preview(outbox.last["html"], 10_000)


@pytest.mark.parametrize("send, args", [
    ("send_payment_receipt_email", ("b@example.com", "Asha", "Launch", "249.00", "USD", "https://x.example/o")),
    ("send_order_accepted_email", ("b@example.com", "Asha", "Launch", "249.00", "USD", "https://x.example/o")),
    ("send_cancellation_email", ("b@example.com", "Asha", "Launch", "80.00", "USD", "https://x.example/o")),
])
def test_booking_notices_keep_amount_labels_apart(outbox, send, args):
    getattr(em, send)(*args)
    assert seams(outbox.last["html"]) == [], send


# ── the contact form, end to end ───────────────────────────────────────────────────────

def test_the_contact_enquiry_and_its_confirmation_preview_cleanly(outbox):
    from fastapi.testclient import TestClient

    import app.main as main_app
    from app import ratelimit
    from app.routers import contact as contact_router

    ratelimit._HITS.clear()
    contact_router._RECENT.clear()
    try:
        with TestClient(main_app.app) as c:
            r = c.post("/api/contact", json={
                "first": "Ada", "last": "Lovelace", "email": "ada@example.com",
                "org": "Analytical Engines", "country": "United Kingdom",
                "topic": "Procurement, licensing & commercial terms",
                "message": "We would like to move to the Pro plan."})
        assert r.status_code == 202, r.text
    finally:
        ratelimit._HITS.clear()
        contact_router._RECENT.clear()
    assert len(outbox.sent) == 2                      # the team's copy, then the visitor's
    for msg in outbox.sent:
        # THE BUG: "NameAda LovelaceWork emailada@example.comOrganization..."
        assert seams(msg["html"]) == [], msg["subject"]
    assert "Name Ada Lovelace Work email ada@example.com" in preview(outbox.sent[0]["html"], 10_000)


# ── every template ─────────────────────────────────────────────────────────────────────

def _sample(param):
    if "datetime" in str(param.annotation):
        return datetime(2026, 12, 24, 5, 30, tzinfo=timezone.utc)
    n, ann = param.name.lower(), str(param.annotation)
    if "int" in ann or n.endswith(("minutes", "_days", "count", "hours", "seconds", "limit")):
        return 15
    if "bool" in ann or n.startswith(("is_", "has_", "date_changed")):
        return False
    if "list" in ann or n.endswith(("rows", "lines", "items", "services", "obligations")):
        return [("Field", "Value")] if "rows" in n else ["First item", "Second item"]
    if "url" in n or n.endswith("link"):
        return "https://zoikostream.example/path"
    return "Sample text"


def _render_all():
    rendered = {}
    for name, fn in sorted(inspect.getmembers(em, inspect.isfunction)):
        if not name.startswith("send_") or fn.__module__ != em.__name__:
            continue
        box = Outbox()
        args, kwargs = [], {}
        for p in inspect.signature(fn).parameters.values():
            if p.default is not inspect.Parameter.empty:
                continue
            v = "nobody@example.com" if p.name in ("to", "email") else _sample(p)
            (kwargs.__setitem__(p.name, v) if p.kind is p.KEYWORD_ONLY else args.append(v))
        with patch.object(em, "_send", box), \
                patch.object(em.settings, "ENVIRONMENT", "development"):
            try:
                fn(*args, **kwargs)
            except Exception:  # noqa: BLE001 - needs typed/variant args; covered by its layout
                continue
        if box.sent:
            rendered[name] = box.last
    return rendered


RENDERED = _render_all()


def test_the_sweep_covers_most_templates():
    # Guard against a silently empty sweep: the generic arguments render the large majority.
    assert len(RENDERED) >= 150, len(RENDERED)


def test_no_template_runs_words_together_in_its_preview():
    glued = {name: seams(msg["html"])[:2] for name, msg in RENDERED.items() if seams(msg["html"])}
    assert glued == {}


def test_every_plain_text_part_is_clean_text_with_line_breaks():
    for name, msg in RENDERED.items():
        text = msg["text"]
        if not text:
            continue
        assert not re.search(r"<(p|td|tr|div|table|br|a)\b", text), f"{name}: markup in text part"
        assert not re.search(r"[a-z0-9][.!?][A-Z][a-z]", text), f"{name}: sentences run together"
        assert "\n" in text, f"{name}: plain text has no line breaks"
