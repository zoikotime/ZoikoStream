"""Plan, usage & billing: a renewal date is only ever shown when it is still ahead (bug #11).

── THE BUG ─────────────────────────────────────────────────────────────────────────────
On 2026-12-05 an active Business plan ($249/month, billed monthly) read "Renews on
Nov 14, 2026" - 21 days in the past.

`subscriptions.current_period_end` is Stripe's period boundary. It moves forward only when a
`customer.subscription.updated` webhook for the renewal is applied
(crud.admin.apply_subscription_provider_event). When that delivery is missed - no
`stripe listen` locally, a dropped or failed delivery anywhere else - the column keeps the
previous boundary forever, and the Billing page printed whatever it held under "Renews on",
for every status: past_due and canceled included.

── THE FIX ─────────────────────────────────────────────────────────────────────────────
1. `org.subscription_renewal` states what is actually known, judged by the SERVER's clock:
   a future boundary on a renewing subscription "renews"; a boundary already passed with no
   renewal recorded is "renewal_pending" (and carries the PAST date as the period that
   ended, never as an upcoming renewal); past_due, canceled, expired, suspended and trials
   each say so; no boundary at all is "unknown". No date is ever computed or invented, and
   no status is changed locally - Past Due / Canceled still come only from the provider.
2. The existing read-only Stripe pull (subscription_sync) now also repairs exactly this
   shape: a Stripe-linked renewing subscription whose stored boundary has passed is re-read,
   and Stripe's own current period end is recorded the same way the missed webhook would
   have recorded it. If Stripe cannot be read, nothing changes and the page keeps saying
   the renewal is unconfirmed.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.db import SessionLocal
from app.models import Organization, Plan, Subscription, User
from app.services import org as org_svc
from app.services import payments as payment_svc
from app.services import subscription_sync as sync_svc

UTC = timezone.utc
# The report's "current date".
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
NOV_14 = datetime(2026, 11, 14, 9, 0, tzinfo=UTC)     # the stale boundary on the report
DEC_14 = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)     # what Stripe moved it to


def sub(status="active", period_end=None, trial_ends=None, cancelled=None, stripe=True):
    return SimpleNamespace(
        id="row-1", org_id="org-1", status=status, current_period_end=period_end,
        trial_ends_at=trial_ends, cancelled_at=cancelled, plan_id="plan-biz",
        stripe_subscription_id="sub_1" if stripe else None, stripe_customer_id="cus_1",
        checkout_session_ref=None, billing_interval="monthly")


def renewal(s, now=NOW):
    return org_svc.subscription_renewal(s, now)


# ── 1. what the card is told, per state ────────────────────────────────────────────────

def test_the_reported_case_is_not_an_upcoming_renewal():
    """Active monthly plan, boundary Nov 14, viewed Dec 5: the period ENDED, no renewal is on
    record. The date is reported as when the period ended, not as a renewal."""
    r = renewal(sub(period_end=NOV_14))
    assert r["state"] == "renewal_pending"
    assert r["date"] == NOV_14
    assert r["state"] != "renews"


def test_an_upcoming_boundary_is_a_renewal_date():
    r = renewal(sub(period_end=DEC_14))
    assert r == {"state": "renews", "date": DEC_14}


def test_a_scheduled_plan_change_still_renews_on_its_boundary():
    assert renewal(sub("plan_change_scheduled", DEC_14))["state"] == "renews"
    assert renewal(sub("plan_change_scheduled", NOV_14))["state"] == "renewal_pending"


def test_the_boundary_instant_itself_is_no_longer_upcoming():
    assert renewal(sub(period_end=NOW))["state"] == "renewal_pending"
    assert renewal(sub(period_end=NOW + timedelta(seconds=1)))["state"] == "renews"


def test_a_naive_stored_boundary_is_read_as_utc():
    assert renewal(sub(period_end=NOV_14.replace(tzinfo=None)))["state"] == "renewal_pending"
    assert renewal(sub(period_end=DEC_14.replace(tzinfo=None)))["state"] == "renews"


def test_missing_renewal_information_is_reported_not_invented():
    r = renewal(sub(period_end=None))
    assert r == {"state": "unknown", "date": None}


@pytest.mark.parametrize("period_end", [NOV_14, DEC_14, None])
def test_past_due_never_reads_as_a_renewal(period_end):
    r = renewal(sub("past_due", period_end))
    assert r["state"] == "past_due"
    assert r["date"] is None, "a past-due plan is not promised any renewal date"


@pytest.mark.parametrize("status", ["canceled", "cancelled", "closed"])
def test_a_cancelled_subscription_never_reads_as_a_renewal(status):
    r = renewal(sub(status, DEC_14, cancelled=NOV_14))
    assert r["state"] == "canceled"
    assert r["date"] == NOV_14        # when it was cancelled, a recorded fact


def test_an_expired_trial_never_reads_as_a_renewal():
    r = renewal(sub("trial_expired", None, trial_ends=NOV_14))
    assert r == {"state": "expired", "date": NOV_14}


def test_a_suspended_subscription_never_reads_as_a_renewal():
    assert renewal(sub("suspended", DEC_14)) == {"state": "suspended", "date": None}


@pytest.mark.parametrize("status", ["trialing", "trial"])
def test_trials_end_rather_than_renew(status):
    assert renewal(sub(status, DEC_14, trial_ends=DEC_14)) == {"state": "trial_ends",
                                                               "date": DEC_14}
    assert renewal(sub(status, DEC_14, trial_ends=NOV_14)) == {"state": "trial_ended",
                                                               "date": NOV_14}
    # No trial end on record: the period end is NOT borrowed.
    assert renewal(sub(status, DEC_14, trial_ends=None)) == {"state": "trial", "date": None}


@pytest.mark.parametrize("status", ["conversion_pending", "pending_activation"])
def test_an_activation_in_progress_promises_nothing(status):
    assert renewal(sub(status, DEC_14)) == {"state": "pending_activation", "date": None}


def test_no_subscription_and_an_unknown_state():
    assert renewal(None) == {"state": "none", "date": None}
    assert renewal(sub("trial_eligible", None)) == {"state": "none", "date": None}
    assert renewal(sub("banana", DEC_14)) == {"state": "unknown", "date": None}


# ── 2. the overview payload the Billing page reads (real database, rolled back) ────────

@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(org_svc, "_now", lambda: NOW)
    s = SessionLocal()
    try:
        yield s
    finally:
        s.rollback()
        s.close()


def _tenant(db, status, **sub_kw):
    org = Organization(name=f"renewal-{uuid.uuid4().hex[:8]}", status="active")
    db.add(org)
    db.flush()
    db.add(User(org_id=org.id, full_name="Owner", role="org_admin", is_active=True,
                email=f"r{uuid.uuid4().hex[:10]}@example.com",
                username=f"r{uuid.uuid4().hex[:10]}", password_hash="x"))
    plan = Plan(name="Business", slug=f"biz-{uuid.uuid4().hex[:8]}", price_monthly=249,
                currency="USD", is_active=True)
    db.add(plan)
    db.flush()
    db.add(Subscription(org_id=org.id, plan_id=plan.id, status=status, seats=1,
                        billing_interval="monthly", **sub_kw))
    db.flush()
    return org


def test_the_overview_reports_the_stale_period_as_pending(db):
    org = _tenant(db, "active", current_period_end=NOV_14)
    ent = org_svc.entitlements(db, org)
    assert ent["renewal"] == {"state": "renewal_pending", "date": NOV_14}
    # The stored boundary itself is still reported as-is, for the screens that need it.
    assert ent["current_period_end"] == NOV_14
    assert ent["status"] == "active", "no status is changed locally"


def test_the_overview_reports_an_upcoming_renewal(db):
    org = _tenant(db, "active", current_period_end=DEC_14)
    assert org_svc.entitlements(db, org)["renewal"] == {"state": "renews", "date": DEC_14}


def test_the_overview_reports_past_due(db):
    org = _tenant(db, "past_due", current_period_end=DEC_14)
    assert org_svc.entitlements(db, org)["renewal"]["state"] == "past_due"


def test_a_cancelled_or_expired_tenant_is_told_so_not_promised_a_renewal(db):
    """Not entitled, so the card has no plan. It still says WHY there is no plan, from the
    subscription row the organization actually has, and the period end left on a cancelled
    row (Dec 14 here) is never offered as a renewal."""
    for status, kw, expected in (
            ("canceled", {"current_period_end": DEC_14, "cancelled_at": NOV_14},
             {"state": "canceled", "date": NOV_14}),
            ("trial_expired", {"trial_ends_at": NOV_14},
             {"state": "expired", "date": NOV_14})):
        org = _tenant(db, status, **kw)
        ent = org_svc.entitlements(db, org)
        assert ent["plan"] is None and ent["status"] is None
        assert ent["renewal"] == expected


def test_an_organization_that_never_subscribed_has_nothing_to_renew(db):
    org = Organization(name=f"renewal-{uuid.uuid4().hex[:8]}", status="active")
    db.add(org)
    db.flush()
    assert org_svc.entitlements(db, org)["renewal"] == {"state": "none", "date": None}
    trial_eligible = _tenant(db, "trial_eligible")
    assert org_svc.entitlements(db, trial_eligible)["renewal"] == {"state": "none",
                                                                   "date": None}


def test_the_overview_reports_missing_renewal_information(db):
    org = _tenant(db, "active")
    assert org_svc.entitlements(db, org)["renewal"] == {"state": "unknown", "date": None}


# ── 3. the authoritative repair: re-read Stripe for a passed boundary ──────────────────

class _Remote:
    def __init__(self, status="active", period_end=DEC_14):
        self.provider_subscription_ref = "sub_1"
        self.provider_status = status
        self.price_ids = ("price_business_m",)
        self.provider_interval = "month"
        self.current_period_end = period_end
        self.stripe_customer_id = "cus_1"


class _Db:
    def __init__(self):
        self.commits = 0

    def commit(self):
        self.commits += 1


@pytest.fixture
def provider(monkeypatch):
    state = {"remote": _Remote(), "raise": None, "calls": [], "applied": []}

    class _Provider:
        def retrieve_subscription(self, ref):
            state["calls"].append(ref)
            if state["raise"] is not None:
                raise state["raise"]
            return state["remote"]

    monkeypatch.setattr(sync_svc, "settings_stripe_ready", lambda: True)
    monkeypatch.setattr(sync_svc.payment_svc, "get_provider", lambda name: _Provider())
    monkeypatch.setattr(sync_svc.admin_crud, "resolve_plan_for_provider_price",
                        lambda db, ids: (SimpleNamespace(id="plan-biz", slug="business"), None))

    def _apply(db, s, *, new_state, current_period_end=None, **kw):
        # What the real applier does with a replayed state: record the boundary, change
        # nothing else, report "not a transition".
        state["applied"].append((new_state, current_period_end, kw.get("reason")))
        if current_period_end is not None:
            s.current_period_end = current_period_end
        if new_state == s.status:
            return False, None
        s.status = new_state
        return True, None

    monkeypatch.setattr(sync_svc.admin_crud, "apply_subscription_provider_event", _apply)
    monkeypatch.setattr(sync_svc, "_now", lambda: NOW)
    return state


def test_a_passed_boundary_on_a_stripe_subscription_is_eligible_for_a_re_read(provider):
    assert sync_svc.needs_provider_sync(sub(period_end=NOV_14)) is True
    assert sync_svc.needs_provider_sync(sub("active", NOW)) is True


def test_a_scheduled_plan_change_is_left_to_its_own_sweep(provider):
    """Its passed boundary means the scheduled change is DUE - maintenance.apply_scheduled_
    plan_changes' business. Re-reading Stripe here would walk it back to `active` and strand
    the pending change, so it is never eligible."""
    assert sync_svc.needs_provider_sync(sub("plan_change_scheduled", NOV_14)) is False


def test_a_healthy_subscription_is_still_never_re_read(provider):
    """The gate for spending a Stripe call stays narrow."""
    assert sync_svc.needs_provider_sync(sub(period_end=DEC_14)) is False
    assert sync_svc.needs_provider_sync(sub(period_end=None)) is False
    assert sync_svc.needs_provider_sync(sub(period_end=NOV_14, stripe=False)) is False
    assert sync_svc.needs_provider_sync(sub("past_due", NOV_14)) is False
    assert sync_svc.needs_provider_sync(sub("trialing", NOV_14)) is False


def test_stripes_own_period_end_replaces_the_stale_one(provider):
    s = sub(period_end=NOV_14)
    out = sync_svc.sync_from_provider(_Db(), s)
    assert out["outcome"] == sync_svc.SYNC_PERIOD_REFRESHED and out["applied"] is True
    assert s.current_period_end == DEC_14
    assert s.status == "active"
    # Recorded through the one applier, marked as a pull.
    assert provider["applied"] == [("active", DEC_14, "stripe:reconcile_on_read")]
    assert renewal(s)["state"] == "renews"
    assert sync_svc.needs_provider_sync(s) is False, "self-limiting once repaired"


def test_a_boundary_still_ahead_is_never_rewritten(provider):
    """Only a PASSED boundary is repaired. A healthy row is current, whatever Stripe's value,
    so syncing it again changes nothing (the existing idempotency contract)."""
    provider["remote"] = _Remote(period_end=DEC_14 + timedelta(days=31))
    s = sub(period_end=DEC_14)
    out = sync_svc.sync_from_provider(_Db(), s)
    assert out["outcome"] == sync_svc.SYNC_ALREADY_CURRENT and out["applied"] is False
    assert s.current_period_end == DEC_14
    assert provider["applied"] == []


def test_when_stripe_says_the_same_stale_date_nothing_is_invented(provider):
    provider["remote"] = _Remote(period_end=NOV_14)
    s = sub(period_end=NOV_14)
    out = sync_svc.sync_from_provider(_Db(), s)
    assert out["outcome"] == sync_svc.SYNC_ALREADY_CURRENT and out["applied"] is False
    assert s.current_period_end == NOV_14
    assert renewal(s)["state"] == "renewal_pending"


def test_when_stripe_reports_past_due_the_provider_state_is_followed(provider):
    """"Transition to Past Due if renewal did not occur" - decided by Stripe, not locally."""
    provider["remote"] = _Remote(status="past_due", period_end=DEC_14)
    s = sub(period_end=NOV_14)
    out = sync_svc.sync_from_provider(_Db(), s)
    assert out["outcome"] == sync_svc.SYNC_APPLIED
    assert s.status == "past_due"
    assert renewal(s)["state"] == "past_due"


def test_when_stripe_cannot_be_read_nothing_changes(provider):
    provider["raise"] = payment_svc.PaymentProviderError("down")
    s = sub(period_end=NOV_14)
    out = sync_svc.sync_from_provider(_Db(), s)
    assert out["outcome"] == sync_svc.SYNC_PROVIDER_ERROR and out["applied"] is False
    assert s.current_period_end == NOV_14
    assert renewal(s)["state"] == "renewal_pending"


def test_without_stripe_configured_nothing_changes(monkeypatch):
    monkeypatch.setattr(sync_svc, "settings_stripe_ready", lambda: False)
    s = sub(period_end=NOV_14)
    out = sync_svc.sync_from_provider(_Db(), s)
    assert out["applied"] is False and s.current_period_end == NOV_14
