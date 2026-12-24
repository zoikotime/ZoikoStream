"""Regression for the QA report of 2026-12-23 (chatbot bugs #4, #10, #14).

#4: "Show upcoming events" answered "0 upcoming event(s)" while the Events page listed two. The
readiness list was the platform's next 200 events, filtered to the organization afterwards, and
only knew the scheduled/published statuses (the Events page also counts ready-to-arm and armed)."""
import uuid
from datetime import datetime, timedelta, timezone

from app.models import Event


def _soon(days):
    return datetime.now(timezone.utc) + timedelta(days=days)


def test_armed_and_ready_to_arm_events_count_as_upcoming(world, ask):
    org = world.org(); admin = world.user(org)
    world.event(org, admin, title="Special friday", status="armed", start_time=_soon(6))
    world.event(org, admin, title="Almost ready", status="ready_to_arm", start_time=_soon(7))
    world.event(org, admin, title="Plain scheduled", status="scheduled", start_time=_soon(8))
    text = ask(world.headers(admin), "Show upcoming events")["message"]["text"]
    assert "3 upcoming" in text
    for title in ("Special friday", "Almost ready", "Plain scheduled"):
        assert title in text


def test_drafts_ended_deleted_and_other_orgs_are_not_upcoming(world, ask):
    org = world.org(); admin = world.user(org)
    other = world.org(); other_admin = world.user(other)
    world.event(org, admin, title="Mine", status="published", start_time=_soon(3))
    world.event(org, admin, title="A draft", status="draft", start_time=_soon(3))
    world.event(org, admin, title="Already over", status="ended", start_time=_soon(-3))
    gone = world.event(org, admin, title="Deleted one", status="published", start_time=_soon(3))
    gone.deleted_at = datetime.now(timezone.utc)
    world.db.commit()
    world.event(other, other_admin, title="Somebody else's", status="published", start_time=_soon(3))
    text = ask(world.headers(admin), "Show upcoming events")["message"]["text"]
    assert "1 upcoming" in text and "Mine" in text
    for hidden in ("A draft", "Already over", "Deleted one", "Somebody else's"):
        assert hidden not in text


def test_an_orgs_events_are_not_pushed_out_by_other_tenants(world, ask):
    """The platform's next 200 events all belong to someone else and start sooner."""
    org = world.org(); admin = world.user(org)
    crowd = world.org(); crowd_admin = world.user(crowd)
    world.db.add_all(
        Event(org_id=crowd.id, created_by=crowd_admin.id, title=f"Crowd {i}", status="published",
              visibility="public", start_time=_soon(1) + timedelta(minutes=i))
        for i in range(220))
    world.db.commit()
    world.event(org, admin, title="Special friday", status="published", start_time=_soon(6))
    text = ask(world.headers(admin), "Show upcoming events")["message"]["text"]
    assert "1 upcoming" in text and "Special friday" in text
