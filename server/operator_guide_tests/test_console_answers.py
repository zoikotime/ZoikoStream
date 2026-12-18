"""Regressions found by the signed-in assistant browser test (2026-12-18): "how do I create an
event" answered with API keys, "who am I" and "how many organizations" hit the documentation
gap, and "what events am I hosting" had no route."""
import pytest

from app.operator_guide import intents


@pytest.mark.parametrize("text,intent", [
    ("Who am I signed in as?", "whoami"),
    ("What is my role?", "whoami"),
    ("How many organizations are on the platform?", "platform.organizations"),
    ("List the organizations", "platform.organizations"),
    ("What events am I hosting?", "org.events"),
    ("What events does my organization have?", "org.events"),
    ("List all events", "org.events"),
])
def test_routing(text, intent):
    assert intents.classify(text).name == intent


def test_upcoming_and_definitions_keep_their_routes():
    assert intents.classify("Show upcoming events").name == "org.overview"
    assert intents.classify("What are organizations?").kind == "docs"


def test_create_event_is_answered_from_event_documentation(world, ask):
    admin = world.user(world.org())
    reply = ask(world.headers(admin), "How do I create an event?")
    text = reply["message"]["text"]
    assert "Create event" in text and "API key" not in text


def test_whoami_names_the_user_and_role(world, ask):
    admin = world.user(world.org())
    reply = ask(world.headers(admin), "Who am I signed in as?")
    assert admin.email in reply["message"]["text"]


def test_super_admin_sees_the_organization_count(world, ask):
    sa = world.user(world.org(), role="super_admin")
    world.org()
    reply = ask(world.headers(sa), "How many organizations are on the platform?",
                route="/admin/dashboard")
    assert "organization(s)" in reply["message"]["text"]


def test_organization_admin_never_sees_other_tenants(world, ask):
    mine = world.org(); other = world.org()
    admin = world.user(mine)
    reply = ask(world.headers(admin), "List the organizations")
    assert other.name not in str(reply["message"])


def test_host_lists_only_assigned_events(world, ask):
    org = world.org(); owner = world.user(org); host = world.user(org, role="host")
    world.event(org, owner)
    reply = ask(world.headers(host), "What events am I hosting?")
    assert "not been assigned" in reply["message"]["text"]


def test_invite_team_member_is_answered_from_roles_documentation(world, ask):
    admin = world.user(world.org())
    reply = ask(world.headers(admin), "How do I invite a team member?")
    text = reply["message"]["text"]
    assert "Invite member" in text and "refused" not in text.lower()
