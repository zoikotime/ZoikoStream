"""Trust & Safety: a resolved case is read-only until somebody deliberately reopens it.

  Lock      PATCH /admin/incidents/{id} refuses every change to a resolved case — status,
            severity, commander, and any mix of them — and the row is left exactly as it was,
            resolution time included. The refusal is audited.
  Reopen    POST /admin/incidents/{id}/reopen is the only way back. It works on a resolved case
            only, and its audit row keeps the resolution time the case itself then clears. The
            two are one transaction: a case is never open without the entry saying who reopened it.
  Read      GET /admin/incidents/{id} answers for one case whatever its status, which the console's
            filtered list cannot.
  Access    Every route is super-admin only. An organization's own admin is refused even for
            a case about their organization, and nothing changes.
"""
import threading
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import event
from starlette.testclient import TestClient

import app.main as m
from app.db import SessionLocal
from app.models import AuditLog, Organization, User
from app.models.platform_ops import Incident
from app.security import create_access_token, hash_password
from app.services import activity_log

TAG = f"irl{uuid.uuid4().hex[:6]}"


class World:
    def __init__(self):
        self.db = SessionLocal()
        self.users, self.orgs, self.incidents = [], [], []
        self.staff = self.org("Staff")
        self.tenant = self.org("Tenant")
        self.other = self.org("Other tenant")
        self.admin = self.user(self.staff, "super_admin")
        self.second_admin = self.user(self.staff, "super_admin")
        self.db.commit()

    def org(self, name):
        o = Organization(name=f"{TAG} {name}", status="active")
        self.db.add(o)
        self.db.flush()
        self.orgs.append(o.id)
        return o

    def user(self, org, role):
        u = User(org_id=org.id, full_name=f"{TAG} {role}", role=role, is_active=True,
                 email=f"{TAG}-{uuid.uuid4().hex[:10]}@example.com",
                 username=f"u{uuid.uuid4().hex[:12]}", password_hash=hash_password("x"),
                 email_verified=True)
        self.db.add(u)
        self.db.commit()
        self.users.append(u.id)
        return u

    def client(self, user=None, **options):
        c = TestClient(m.app, **options)
        if user is not None:
            c.headers.update({"Authorization": f"Bearer {create_access_token(user, remember=False)}"})
        return c

    def case(self, *, resolved=True, org=None, severity="sev3"):
        """A case taken through the real API, so its audit trail is the real one."""
        c = self.client(self.admin)
        made = c.post("/api/admin/incidents", json={
            "title": f"{TAG} server issue", "severity": severity,
            "org_id": str(org.id) if org else None})
        assert made.status_code == 201, made.text
        incident_id = made.json()["id"]
        self.incidents.append(uuid.UUID(incident_id))
        if resolved:
            done = c.patch(f"/api/admin/incidents/{incident_id}", json={"status": "resolved"})
            assert done.status_code == 200 and done.json()["resolved_at"], done.text
        return incident_id

    def stored(self, incident_id):
        self.db.expire_all()
        i = self.db.get(Incident, uuid.UUID(incident_id))
        return {"status": i.status, "severity": i.severity, "commander": i.commander,
                "resolved_at": i.resolved_at}

    def audit(self, incident_id, action=None):
        self.db.expire_all()
        q = self.db.query(AuditLog).filter(AuditLog.target_type == "incident",
                                           AuditLog.target_id == incident_id)
        if action:
            q = q.filter(AuditLog.action == action)
        return q.order_by(AuditLog.created_at).all()

    def cleanup(self):
        db = self.db
        db.rollback()
        try:
            db.query(Incident).filter(Incident.id.in_(self.incidents or [uuid.uuid4()])).delete(synchronize_session=False)
            db.query(AuditLog).filter(AuditLog.actor_id.in_(self.users)).delete(synchronize_session=False)
            db.query(User).filter(User.id.in_(self.users)).delete(synchronize_session=False)
            db.query(Organization).filter(Organization.id.in_(self.orgs)).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()


@pytest.fixture
def w():
    world = World()
    try:
        yield world
    finally:
        world.cleanup()


# ── the lock ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("change", [
    {"severity": "sev1"},
    {"commander": "Someone Else"},
    {"status": "open"},
    {"status": "investigating"},
    {"status": "resolved"},
    {"status": "monitoring", "severity": "sev4", "commander": "Someone Else"},
])
def test_a_resolved_case_refuses_every_change(w, change):
    case = w.case()
    before = w.stored(case)

    r = w.client(w.admin).patch(f"/api/admin/incidents/{case}", json=change)

    assert r.status_code == 409, r.text
    assert "reopen" in r.json()["detail"].lower(), "the refusal has to say what to do instead"
    assert w.stored(case) == before


def test_a_refused_change_is_audited_as_refused_and_adds_no_update_entry(w):
    case = w.case()
    updates = len(w.audit(case, "incident.update"))

    w.client(w.admin).patch(f"/api/admin/incidents/{case}", json={"severity": "sev1"})

    [refused] = w.audit(case, "incident.update_rejected")
    assert refused.outcome == "rejected"
    assert refused.actor_id == w.admin.id
    assert refused.meta["requested"] == {"severity": "sev1"}
    assert len(w.audit(case, "incident.update")) == updates, "nothing was updated, so no row may say so"


def test_an_unresolved_case_is_still_editable(w):
    case = w.case(resolved=False)
    c = w.client(w.admin)
    for change in ({"status": "investigating"}, {"severity": "sev1"}, {"status": "monitoring"},
                   {"commander": "Someone Else"}, {"status": "open"}):
        r = c.patch(f"/api/admin/incidents/{case}", json=change)
        assert r.status_code == 200, (change, r.text)
        assert all(r.json()[k] == v for k, v in change.items())
    assert w.audit(case, "incident.update_rejected") == []


def test_resolving_can_carry_a_last_severity_change(w):
    # Locked from the moment it IS resolved, not while it is being resolved.
    case = w.case(resolved=False)
    r = w.client(w.admin).patch(f"/api/admin/incidents/{case}",
                                json={"status": "resolved", "severity": "sev2"})
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["severity"]) == ("resolved", "sev2")
    assert r.json()["resolved_at"]


def test_an_edit_racing_a_resolution_does_not_slip_through(w):
    # Another operator's resolve is written but not yet committed when this edit arrives. The edit
    # has to wait for it and then be refused, not read the old "open" and overwrite the case.
    case = w.case(resolved=False)
    client = w.client(w.admin)
    row = w.db.get(Incident, uuid.UUID(case), with_for_update=True)
    row.status, row.resolved_at = "resolved", datetime.now(timezone.utc)
    w.db.flush()

    answers = []
    edit = threading.Thread(target=lambda: answers.append(
        client.patch(f"/api/admin/incidents/{case}", json={"severity": "sev1"})))
    edit.start()
    edit.join(1.5)
    assert edit.is_alive(), "the edit did not wait for the resolution"
    w.db.commit()
    edit.join(20)

    assert [r.status_code for r in answers] == [409]
    assert (w.stored(case)["status"], w.stored(case)["severity"]) == ("resolved", "sev3")


# ── reopening ──────────────────────────────────────────────────────────────────────────

def test_reopening_is_its_own_action_and_unlocks_the_case(w):
    case = w.case()
    c = w.client(w.admin)

    r = c.post(f"/api/admin/incidents/{case}/reopen", json={"reason": "It came back"})

    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["resolved_at"]) == ("open", None)
    assert r.json()["severity"] == "sev3", "reopening changes nothing else"
    assert c.patch(f"/api/admin/incidents/{case}", json={"severity": "sev1"}).status_code == 200


def test_reopening_keeps_the_earlier_resolution_in_the_audit_trail(w):
    case = w.case()
    resolved_at = w.stored(case)["resolved_at"]

    w.client(w.second_admin).post(f"/api/admin/incidents/{case}/reopen", json={"reason": "It came back"})

    [row] = w.audit(case, "incident.reopen")
    assert row.outcome == "applied" and row.actor_id == w.second_admin.id
    assert (row.meta["from_status"], row.meta["to_status"]) == ("resolved", "open")
    assert datetime.fromisoformat(row.meta["resolved_at"]) == resolved_at
    assert row.meta["reason"] == "It came back"
    # The case's earlier entries are untouched: created, resolved, then reopened.
    assert [a.action for a in w.audit(case)] == ["incident.create", "incident.update", "incident.reopen"]


def test_a_case_can_be_resolved_and_reopened_again_with_each_resolution_kept(w):
    case = w.case()
    c = w.client(w.admin)
    first = w.stored(case)["resolved_at"]
    assert c.post(f"/api/admin/incidents/{case}/reopen", json={}).status_code == 200
    assert c.patch(f"/api/admin/incidents/{case}", json={"status": "resolved"}).status_code == 200
    second = w.stored(case)["resolved_at"]
    assert second > first
    assert c.patch(f"/api/admin/incidents/{case}", json={"severity": "sev1"}).status_code == 409
    assert c.post(f"/api/admin/incidents/{case}/reopen", json={}).status_code == 200

    kept = [datetime.fromisoformat(a.meta["resolved_at"]) for a in w.audit(case, "incident.reopen")]
    assert kept == [first, second]


@pytest.mark.parametrize("status", ["open", "investigating", "monitoring"])
def test_only_a_resolved_case_can_be_reopened(w, status):
    case = w.case(resolved=False)
    c = w.client(w.admin)
    c.patch(f"/api/admin/incidents/{case}", json={"status": status})

    assert c.post(f"/api/admin/incidents/{case}/reopen", json={}).status_code == 409
    assert w.stored(case)["status"] == status, "an investigating case must not be knocked back to open"
    assert w.audit(case, "incident.reopen") == []


def test_reopening_twice_changes_it_once(w):
    case = w.case()
    c = w.client(w.admin)
    assert [c.post(f"/api/admin/incidents/{case}/reopen", json={}).status_code for _ in range(2)] == [200, 409]
    assert len(w.audit(case, "incident.reopen")) == 1


def test_an_unknown_case_is_a_404(w):
    c = w.client(w.admin)
    assert c.post(f"/api/admin/incidents/{uuid.uuid4()}/reopen", json={}).status_code == 404
    assert c.get(f"/api/admin/incidents/{uuid.uuid4()}").status_code == 404


# ── reopening and its audit entry are one transaction ──────────────────────────────────

def _raise(*_):
    raise RuntimeError("audit writer is down")


def _make_the_database_refuse(_mapper, _connection, row):
    row.action = "x" * 500      # the column holds 80, so PostgreSQL itself rejects the INSERT


@pytest.fixture
def broken():
    """broken(model, hook, fault): make that write fail until the test ends, or .undo() is called."""
    active = []

    def undo():
        while active:
            event.remove(*active.pop())

    def install(model, hook, fault):
        event.listen(model, hook, fault)
        active.append((model, hook, fault))

    install.undo = undo
    yield install
    undo()


@pytest.mark.parametrize("fault", [_raise, _make_the_database_refuse], ids=["error", "database-refusal"])
def test_a_case_stays_resolved_when_its_reopening_cannot_be_audited(w, broken, fault):
    case = w.case()
    before, history = w.stored(case), [(a.id, a.action, a.created_at) for a in w.audit(case)]
    c = w.client(w.admin, raise_server_exceptions=False)

    broken(AuditLog, "before_insert", fault)
    assert c.post(f"/api/admin/incidents/{case}/reopen", json={"reason": "It came back"}).status_code == 500

    assert w.stored(case) == before, "reopened with nobody on record as having reopened it"
    assert before["status"] == "resolved" and before["resolved_at"]
    assert [(a.id, a.action, a.created_at) for a in w.audit(case)] == history

    # Nothing is left locked or half done: the same request goes through once auditing works.
    broken.undo()
    assert c.patch(f"/api/admin/incidents/{case}", json={"severity": "sev1"}).status_code == 409
    assert c.post(f"/api/admin/incidents/{case}/reopen", json={"reason": "It came back"}).status_code == 200
    [row] = w.audit(case, "incident.reopen")
    assert datetime.fromisoformat(row.meta["resolved_at"]) == before["resolved_at"]


def test_no_reopening_is_audited_when_the_case_cannot_be_saved(w, broken):
    case = w.case()
    before = w.stored(case)
    broken(Incident, "before_update", _raise)
    r = w.client(w.admin, raise_server_exceptions=False).post(f"/api/admin/incidents/{case}/reopen", json={})
    assert r.status_code == 500
    assert w.stored(case) == before
    assert w.audit(case, "incident.reopen") == [], "the log says it was reopened, and it was not"


def test_simultaneous_reopenings_change_and_audit_it_once(w):
    case = w.case()
    resolved_at = w.stored(case)["resolved_at"]
    # Ids, not the User rows: those belong to this test's one session, which no thread may touch.
    callers = [(user.id, w.client(user)) for user in (w.admin, w.second_admin) * 3]
    answers = []

    def reopen(user_id, client):
        r = client.post(f"/api/admin/incidents/{case}/reopen", json={"reason": f"by {user_id}"})
        answers.append((r.status_code, user_id))

    # The row is held until every request has reached it, so they really do collide: each has
    # begun while the case is resolved, and only one may act on that.
    w.db.get(Incident, uuid.UUID(case), with_for_update=True)
    threads = [threading.Thread(target=reopen, args=caller) for caller in callers]
    for t in threads:
        t.start()
    threads[0].join(2)
    assert all(t.is_alive() for t in threads) and not answers
    w.db.rollback()
    for t in threads:
        t.join(30)

    assert sorted(code for code, _ in answers) == [200] + [409] * (len(callers) - 1)
    [row] = w.audit(case, "incident.reopen")
    [winner] = [user_id for code, user_id in answers if code == 200]
    assert (row.actor_id, row.meta["reason"]) == (winner, f"by {winner}")
    assert datetime.fromisoformat(row.meta["resolved_at"]) == resolved_at


def test_a_reopening_that_waited_is_timed_when_it_happened(w):
    # PostgreSQL's now() is when the transaction began. This request begins before the case is
    # resolved and then waits for the resolver's lock, so that time would put the reopening
    # before the resolution it reversed.
    case = w.case(resolved=False)
    client = w.client(w.admin)
    row = w.db.get(Incident, uuid.UUID(case), with_for_update=True)

    answers = []
    reopen = threading.Thread(target=lambda: answers.append(
        client.post(f"/api/admin/incidents/{case}/reopen", json={})))
    reopen.start()
    reopen.join(1.5)
    assert reopen.is_alive(), "the reopening did not wait for the resolution"
    resolved_at = datetime.now(timezone.utc)
    row.status, row.resolved_at = "resolved", resolved_at
    w.db.commit()
    reopen.join(20)

    assert [r.status_code for r in answers] == [200]
    [entry] = w.audit(case, "incident.reopen")
    assert datetime.fromisoformat(entry.meta["resolved_at"]) == resolved_at
    assert entry.created_at > resolved_at


# ── reading one case ───────────────────────────────────────────────────────────────────

def test_one_case_is_read_as_it_is_now_whatever_its_status(w):
    case = w.case(resolved=False, org=w.tenant)
    c = w.client(w.admin)
    assert c.get(f"/api/admin/incidents/{case}").json()["status"] == "open"

    done = w.client(w.second_admin).patch(f"/api/admin/incidents/{case}", json={"status": "resolved"}).json()

    open_cases = c.get("/api/admin/incidents", params={"status": "open", "page_size": 200}).json()["items"]
    assert case not in [i["id"] for i in open_cases], "why the list cannot answer for an open drawer"
    r = c.get(f"/api/admin/incidents/{case}")
    assert r.status_code == 200, r.text
    assert r.json() == done
    assert r.json()["organization_name"] == w.tenant.name


# ── who may do it ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", ["org_admin", "host", "speaker", "viewer"])
@pytest.mark.parametrize("own_org", [True, False], ids=["own-org", "another-org"])
def test_nobody_below_super_admin_can_touch_a_resolved_case(w, role, own_org):
    # The case is about the caller's own organization in one run and another's in the other:
    # neither makes it theirs to change.
    case = w.case(org=w.tenant)
    before = w.stored(case)
    c = w.client(w.user(w.tenant if own_org else w.other, role))

    assert c.patch(f"/api/admin/incidents/{case}", json={"severity": "sev1"}).status_code == 403
    assert c.patch(f"/api/admin/incidents/{case}", json={"status": "open"}).status_code == 403
    assert c.post(f"/api/admin/incidents/{case}/reopen", json={"reason": "let me in"}).status_code == 403
    assert c.get("/api/admin/incidents").status_code == 403
    assert c.get(f"/api/admin/incidents/{case}").status_code == 403

    assert w.stored(case) == before
    assert w.audit(case, "incident.reopen") == []


def test_a_signed_out_caller_is_refused(w):
    case = w.case()
    before = w.stored(case)
    c = w.client()
    assert c.patch(f"/api/admin/incidents/{case}", json={"severity": "sev1"}).status_code == 401
    assert c.post(f"/api/admin/incidents/{case}/reopen", json={}).status_code == 401
    assert c.get(f"/api/admin/incidents/{case}").status_code == 401
    assert w.stored(case) == before
    assert w.audit(case, "incident.reopen") == []


# ── what the organization is told ──────────────────────────────────────────────────────

def test_the_organizations_activity_log_never_shows_the_staff_reason(w):
    # An incident row carries the affected organization's id, so it appears in that
    # organization's own activity log. The reason is staff text and must not go with it.
    case = w.case(org=w.tenant)
    w.client(w.admin).patch(f"/api/admin/incidents/{case}", json={"commander": "Private Name"})
    w.client(w.admin).post(f"/api/admin/incidents/{case}/reopen", json={"reason": "Suspected insider"})

    shown = {row.action: activity_log.entry_out(row, "other", False, {}, w.tenant.id)
             for row in w.audit(case)}

    assert "Suspected insider" not in str(shown) and "Private Name" not in str(shown)
    assert shown["incident.reopen"]["title"] == "Incident reopened"
    assert shown["incident.update_rejected"]["title"] == "Change incident — rejected"
    assert shown["incident.update_rejected"]["changed_state"] is False
