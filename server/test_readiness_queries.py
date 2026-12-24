"""Readiness for a LIST of commercial events: a fixed number of queries, and the same answer the
single-event go-live gate gives.

Pre-push audit, Dec 24 2026: 20 commercial events took 103 queries to list, because every event
loaded its own order, checks, speakers, speaker sessions and platform setting. They are now read
once per list (crud/commercial.ReadinessRows). The rules did not move, and the tests below hold
the two ways of reading against each other so they can't drift apart.

Runs in a transaction that is ALWAYS rolled back. Run with `pytest test_readiness_queries.py`.
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import event as sa_event, select

# app.main first: see test_moderator_retirement.py for the pre-existing circular import.
import app.main  # noqa: F401
from app.crud import commercial as crud
from app.db import SessionLocal, engine
from app.models import (
    CapacityReservation,
    CatalogVersion,
    CommercialAccount,
    CommercialException,
    ContributorSession,
    Event,
    EventAssignment,
    EventOrder,
    Organization,
    Payment,
    PaymentSchedule,
    ReadinessCheck,
    RefundCredit,
    ServiceProfile,
    User,
)
from app.services import ops

NOW = datetime.now(timezone.utc)
PAST, SOON = NOW - timedelta(days=2), NOW + timedelta(days=2)


class World:
    """One organization's commercial events, built directly in the database."""

    def __init__(self, db):
        self.db = db
        self.org = self.add(Organization(name=f"rq-{uuid.uuid4().hex[:8]}", status="active"))
        self.owner = self.user("Owner")
        self.account = self.add(CommercialAccount(org_id=self.org.id))
        self.catalog = self.add(CatalogVersion(version_label=uuid.uuid4().hex[:8], vertical="corporate"))

    def add(self, row):
        self.db.add(row)
        self.db.flush()
        return row

    def user(self, name):
        tag = uuid.uuid4().hex[:10]
        return self.add(User(org_id=self.org.id, full_name=name, email=f"rq-{tag}@t.test",
                             username=f"rq{tag}", password_hash="x", role="viewer"))

    def event(self, **kw):
        return self.add(Event(org_id=self.org.id, created_by=self.owner.id, title="Commercial event",
                              status="scheduled", start_time=NOW + timedelta(hours=4),
                              **{"billing_classification": "commercial", **kw}))

    def order(self, ev, status="accepted", version=1, **kw):
        return self.add(EventOrder(
            event_id=ev.id, commercial_account_id=self.account.id, catalog_version_id=self.catalog.id,
            currency="GBP", idempotency_key=uuid.uuid4().hex, status=status, order_version=version, **kw))

    def due(self, order, amount=100, due_at=PAST):
        self.add(PaymentSchedule(event_order_id=order.id, milestone="final", amount=Decimal(amount),
                                 due_at=due_at, required_before_ready=True))
        return order

    def paid(self, order, amount=100, state="paid"):
        return self.add(Payment(event_order_id=order.id, amount=Decimal(amount), currency="GBP",
                                state=state, idempotency_key=uuid.uuid4().hex))

    def remedy(self, order, kind, amount, status="executed"):
        self.add(RefundCredit(event_order_id=order.id, type=kind, amount=Decimal(amount),
                              reason_code="test", status=status))

    def override(self, order, **kw):
        self.add(CommercialException(**{
            "exception_type": "financial_hold_override", "event_order_id": order.id,
            "status": "approved", "overridden_gate": "financial_readiness", "expiry_at": SOON, **kw}))

    def reserve(self, ev, resource, state="hard_reserved"):
        self.add(CapacityReservation(event_id=ev.id, resource_type=resource, state=state))

    def check(self, ev, code, status, minutes_ago):
        self.add(ReadinessCheck(event_id=ev.id, check_code=code, status=status,
                                created_at=NOW - timedelta(minutes=minutes_ago)))

    def profile(self, **kw):
        return self.add(ServiceProfile(**{
            "version_label": uuid.uuid4().hex[:8], "risk_tier": "r2", "name": "Managed",
            "status": "published", **kw}))

    def speaker(self, ev, name="Sam", **session):
        user = self.user(name)
        self.add(EventAssignment(event_id=ev.id, user_id=user.id, role="speaker"))
        if session:
            self.add(ContributorSession(event_id=ev.id, org_id=self.org.id, user_id=user.id,
                                        identity=str(user.id), **session))


READY_SPEAKER = {"state": "ready", "consent_given": True, "preflight_result": {"passed": True},
                 "rehearsal_complete": True}


@pytest.fixture
def world():
    db = SessionLocal()
    try:
        yield World(db)
    finally:
        db.rollback()
        db.close()


def every_kind(w) -> dict:
    """label -> event, one for each way the commercial rules can turn out."""
    out = {}

    def ev(label, **kw):
        out[label] = w.event(**kw)
        return out[label]

    ev("no order")
    w.order(ev("draft order"), "draft")
    w.order(ev("accepted, nothing due"))
    superseded = ev("older accepted order, newer draft")
    w.order(superseded, "accepted", 1)
    w.order(superseded, "draft", 2)
    w.due(w.order(ev("overdue")))
    w.due(w.order(ev("due later")), due_at=SOON)
    w.paid(w.due(w.order(ev("paid"))))
    w.paid(w.due(w.order(ev("payment not collected"))), state="partially_paid")

    refunded = w.due(w.order(ev("paid, then refunded")))
    w.paid(refunded)
    w.remedy(refunded, "refund", 40)
    pending = w.due(w.order(ev("paid, refund only requested")))
    w.paid(pending)
    w.remedy(pending, "refund", 40, status="requested")
    credited = w.due(w.order(ev("part paid, rest credited")))
    w.paid(credited, 60)
    w.remedy(credited, "credit", 40)

    w.override(w.due(w.order(ev("overdue, override approved"))))
    w.override(w.due(w.order(ev("overdue, override expired"))), expiry_at=PAST)
    w.override(w.due(w.order(ev("overdue, override for another gate"))), overridden_gate="capacity")

    profile = w.profile(requires_dual_recording=True, requires_reserved_capacity=True)
    w.order(ev("profile, nothing reserved or checked", risk_tier="r2", service_profile_id=profile.id))
    done = ev("profile, everything in place", risk_tier="r2", service_profile_id=profile.id)
    w.order(done)
    for resource in ("dual_recording", "reserved_capacity"):
        w.reserve(done, resource)
    for code in crud.required_readiness_checks(profile):
        w.check(done, code, "fail", minutes_ago=30)
        w.check(done, code, "pass", minutes_ago=5)      # the newest one counts
    w.order(ev("profile not published", risk_tier="r2", service_profile_id=w.profile(status="draft").id))

    w.reserve(ev("audience approved", expected_audience=9000), crud.AUDIENCE_CAPACITY_RESOURCE)
    w.reserve(ev("audience only soft-held", expected_audience=9000),
              crud.AUDIENCE_CAPACITY_RESOURCE, state="soft_held")

    speakers = ev("speakers", billing_classification="internal", expected_audience=None, risk_tier="r1")
    w.speaker(speakers, "Ana", **READY_SPEAKER)
    w.speaker(speakers, "Ben", **{**READY_SPEAKER, "rehearsal_complete": False})
    w.speaker(speakers, "Cy")
    w.speaker(speakers, "Di", **{**READY_SPEAKER, "state": "removed"})
    return out


def queries(fn) -> int:
    count = 0

    def hit(*_args, **_kw):
        nonlocal count
        count += 1

    sa_event.listen(engine, "before_cursor_execute", hit)
    try:
        fn()
    finally:
        sa_event.remove(engine, "before_cursor_execute", hit)
    return count


def reloaded(w, events) -> list:
    """The events as a request would hold them: read fresh, with nothing else cached."""
    ids, _ = [e.id for e in events], w.db.flush()
    w.db.expunge_all()
    return list(w.db.scalars(select(Event).where(Event.id.in_(ids))).all())


def test_the_number_of_queries_does_not_grow_with_the_list(world):
    """20 commercial events with speakers took 103 queries. The same page now takes the same
    number whether it lists 2 events or 40, orders and payments included."""
    events = []
    for i in range(40):
        ev = world.event()
        world.speaker(ev, f"Speaker {i}", **READY_SPEAKER)
        world.speaker(ev, f"Guest {i}")
        order = world.due(world.order(ev))
        world.paid(order, 50)
        world.override(order)
        events.append(ev)

    cost = {n: queries(lambda page=reloaded(world, events[:n]): ops.readiness_many(world.db, page))
            for n in (2, 20, 40)}
    assert cost[2] == cost[20] == cost[40], cost
    assert cost[40] <= 14, cost


def test_the_overview_list_is_batched_too(world):
    for _ in range(12):
        world.speaker(world.event())
    org_id = world.org.id
    reloaded(world, [])

    def cost(limit):
        world.db.expunge_all()
        return queries(lambda: ops.event_readiness(
            world.db, True, limit=limit, high_impact_only=False, org_id=org_id))

    assert cost(2) == cost(12)


def test_a_self_service_page_pays_nothing_for_the_commercial_gate(world):
    events = [world.event(billing_classification="internal") for _ in range(10)]
    page = reloaded(world, events)
    assert queries(lambda: ops.readiness_many(world.db, page)) <= 4


def test_a_list_and_the_go_live_gate_give_the_same_answer(world):
    """The whole evaluation, reasons included, for every kind of commercial event: read one
    event at a time, as Go Live does, and read as a list."""
    kinds = every_kind(world)
    rows = crud.ReadinessRows(world.db, list(kinds.values()))
    seen = {}
    for label, ev in kinds.items():
        alone = crud.evaluate_readiness(world.db, ev, crud.get_current_order(world.db, ev.id))
        listed = crud.evaluate_readiness(world.db, ev, rows.orders.get(ev.id), rows)
        assert listed == alone, label
        seen[label] = alone

    # The comparison means something only if the kinds really do turn out differently.
    assert {label for label, e in seen.items() if e["verdict"] == "NORMAL_PASS"} == {
        "accepted, nothing due", "older accepted order, newer draft", "paid",
        "paid, refund only requested", "part paid, rest credited", "profile, everything in place"}
    assert [label for label, e in seen.items() if e["verdict"] == "EXCEPTION_APPROVED"] == [
        "overdue, override approved"]
    assert seen["overdue, override approved"]["exceptions_applied"][0]["exception_id"]
    for label in ("overdue", "payment not collected", "paid, then refunded",
                  "overdue, override expired", "overdue, override for another gate"):
        assert seen[label]["blocking_reasons"] == ["financial readiness is 'financial_hold'"], label
    assert seen["due later"]["blocking_reasons"] == ["financial readiness is 'due'"]
    assert seen["speakers"]["blocking_reasons"] == [
        "contributor 'Ben' has not completed rehearsal",
        "contributor 'Cy' has not been invited", "contributor 'Di' has not been invited"]
    assert any("expected audience" in r for r in seen["audience only soft-held"]["blocking_reasons"])
    assert not any("expected audience" in r for r in seen["audience approved"]["blocking_reasons"])


def test_one_events_evidence_never_clears_another(world):
    """Two organizations' events in one list (the platform console's case): what one has paid,
    reserved, checked or had approved must not count for the other."""
    other = World(world.db)
    profile = world.profile(requires_dual_recording=True)
    results = {}
    for w, complete in ((world, True), (other, False)):
        ev = w.event(risk_tier="r2", service_profile_id=profile.id, expected_audience=9000)
        order = w.due(w.order(ev))
        w.speaker(ev, "Sam", **(READY_SPEAKER if complete else {}))
        if complete:
            w.paid(order)
            w.reserve(ev, "dual_recording")
            w.reserve(ev, crud.AUDIENCE_CAPACITY_RESOURCE)
            for code in crud.required_readiness_checks(profile):
                w.check(ev, code, "pass", minutes_ago=5)
        results[complete] = ev

    rows = ops.GateRows(world.db, list(results.values()))
    gate = {k: ops._commercial_gate(world.db, ev, rows.commercial) for k, ev in results.items()}
    assert gate[True]["passed"], gate[True]["label"]
    assert not gate[False]["passed"]
    for missing in ("contributor 'Sam'", "hard-reserved", "expected audience", "financial_hold",
                    "readiness check"):
        assert missing in gate[False]["label"]
