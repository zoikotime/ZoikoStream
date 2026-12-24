"""Regression from the deployed Operator Guide (2026-12-22): "what my past 5 events?" was answered
with documentation about editing events, and "what is the schedule time of my past event?" with
"You have 0 upcoming event(s)" plus a model line claiming the data was unavailable. Past events
now have their own route and tool; the model may not contradict the facts it was given."""
from datetime import datetime, timedelta, timezone

import pytest

from app.operator_guide import composer, intents


@pytest.mark.parametrize("text,limit", [
    ("what my past 5 events?", 5),
    ("what is the schedule time of my past event?", 5),
    ("show my past events", 5),
    ("What were my last 3 events?", 3),
    ("when was my last event?", 1),
    ("show my latest event", 1),
    ("which events already ended?", 5),
    ("what events did we host?", 5),
    ("event history", 5),
    ("list the 4 most recent events", 4),
    ("what are my past two events", 2),
])
def test_past_event_questions_route_to_the_event_list(text, limit):
    intent = intents.classify(text)
    assert (intent.kind, intent.name) == ("read", "org.events")
    assert intent.params == {"when": "past", "limit": limit}


@pytest.mark.parametrize("text,name", [
    ("How did our events perform?", "org.analytics"),
    ("how did my past events perform?", "org.analytics"),
    ("how many viewers did my last event have", "org.analytics"),
    ("where is the replay of my last event", "event.replay"),
    ("Show upcoming events", "org.overview"),
    ("what is my next event?", "org.overview"),
    ("what is scheduled for next week?", "org.overview"),
])
def test_past_routing_does_not_steal_other_questions(text, name):
    assert intents.classify(text).name == name


def test_destructive_and_definitional_past_questions_are_not_lists():
    assert intents.classify("delete my past events").kind == "blocked"
    assert intents.classify("what does an ended event mean").kind == "docs"


@pytest.mark.parametrize("text", [
    "The schedule time of past events is not available in the provided data.",
    "There is no data about earlier events.",
])
def test_explanation_that_contradicts_the_facts_is_dropped(text):
    assert composer.validate_explanation(text, {}, "You have 0 upcoming event(s).") is None


def test_past_events_answer_lists_titles_and_times(world, ask):
    org = world.org(); admin = world.user(org)
    now = datetime.now(timezone.utc)
    for i, days in enumerate((3, 10, 20)):
        world.event(org, admin, title=f"Done {i}", status="ended",
                    start_time=now - timedelta(days=days))
    world.event(org, admin, title="Ahead", status="scheduled", start_time=now + timedelta(days=4))
    reply = ask(world.headers(admin), "what my past 2 events?")
    text = reply["message"]["text"]
    assert "Done 0" in text and "Done 1" in text
    assert "Done 2" not in text and "Ahead" not in text
    assert reply["message"]["payload"]["intent"] == "org.events"


def test_no_past_events_is_stated_plainly(world, ask):
    org = world.org(); admin = world.user(org)
    world.event(org, admin, status="scheduled")
    reply = ask(world.headers(admin), "show my past events")
    assert "no past events" in reply["message"]["text"].lower()


def test_no_upcoming_events_points_at_the_latest_past_one(world, ask):
    org = world.org(); admin = world.user(org)
    world.event(org, admin, title="Autumn Summit", status="ended",
                start_time=datetime.now(timezone.utc) - timedelta(days=5))
    reply = ask(world.headers(admin), "Show upcoming events")
    assert "0 upcoming" in reply["message"]["text"]
    assert "Autumn Summit" in reply["message"]["text"]


@pytest.mark.parametrize("status", ["published", "scheduled", "ready_to_arm", "armed"])
def test_every_upcoming_status_is_counted_as_upcoming(world, ask, status):
    """Dec 23 report #4: "0 upcoming event(s)" while an event six days away was Ready to Arm."""
    org = world.org(); admin = world.user(org)
    world.event(org, admin, title="Special friday", status=status,
                start_time=datetime.now(timezone.utc) + timedelta(days=6))
    text = ask(world.headers(admin), "Show upcoming events")["message"]["text"]
    assert "1 upcoming" in text and "0 upcoming" not in text


def test_host_sees_only_own_past_events(world, ask):
    org = world.org(); owner = world.user(org); host = world.user(org, role="host")
    past = datetime.now(timezone.utc) - timedelta(days=5)
    world.event(org, owner, title="Not mine", status="ended", start_time=past)
    mine = world.event(org, owner, title="Assigned to me", status="ended", start_time=past)
    world.assign(mine, host)
    text = ask(world.headers(host), "show my past events")["message"]["text"]
    assert "Assigned to me" in text and "Not mine" not in text
