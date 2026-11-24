"""
Tests for per-user state on shared content (Phase 4): saved events, session
bookmarks, and the isSaved / isBookmarked flags on public endpoints.
"""

import uuid
from datetime import timedelta

from sqlalchemy import event as sqlalchemy_event

from app.models import EventStatus
from tests.conftest import bearer, create_user, login, make_client, test_engine

EVENTS = "/api/v1/events"
SAVED = "/api/v1/me/saved-events"
BOOKMARKS = "/api/v1/me/bookmarks"


async def test_save_and_unsave_are_idempotent(attendee_client, make_event):
    event = await make_event()

    first = await attendee_client.put(f"{SAVED}/{event.id}")
    again = await attendee_client.put(f"{SAVED}/{event.id}")  # a retry, a double tap
    assert first.status_code == again.status_code == 204

    saved = (await attendee_client.get(SAVED)).json()
    assert [item["title"] for item in saved["items"]] == ["Android Builders Connect"]
    assert saved["items"][0]["isSaved"] is True

    assert (await attendee_client.delete(f"{SAVED}/{event.id}")).status_code == 204
    assert (await attendee_client.delete(f"{SAVED}/{event.id}")).status_code == 204  # not saved: still fine
    assert (await attendee_client.get(SAVED)).json()["items"] == []


async def test_only_public_events_can_be_saved(attendee_client, make_event):
    draft = await make_event(status=EventStatus.DRAFT)

    assert (await attendee_client.put(f"{SAVED}/{draft.id}")).status_code == 404
    assert (await attendee_client.put(f"{SAVED}/{uuid.uuid4()}")).status_code == 404


async def test_saved_lists_are_private(client, attendee_client, make_event):
    event = await make_event()
    await attendee_client.put(f"{SAVED}/{event.id}")
    await create_user("someone@example.com")
    tokens = await login(client, "someone@example.com")

    async with make_client(bearer(tokens)) as someone:
        assert (await someone.get(SAVED)).json()["items"] == []
        detail = (await someone.get(f"{EVENTS}/{event.id}")).json()
        assert detail["isSaved"] is False

    assert (await client.get(SAVED)).status_code == 401  # anonymous: no saved list


async def test_is_saved_flag_on_public_endpoints(client, attendee_client, make_event, make_organizer):
    organizer = await make_organizer()
    saved = await make_event("Saved one", organizer=organizer, starts_in=timedelta(days=1))
    await make_event("Not saved", organizer=organizer, starts_in=timedelta(days=2))
    await attendee_client.put(f"{SAVED}/{saved.id}")

    logged_in = (await attendee_client.get(EVENTS)).json()["items"]
    anonymous = (await client.get(EVENTS)).json()["items"]

    assert [(i["title"], i["isSaved"]) for i in logged_in] == [("Saved one", True), ("Not saved", False)]
    assert [i["isSaved"] for i in anonymous] == [False, False]
    assert (await attendee_client.get(f"{EVENTS}/{saved.id}")).json()["isSaved"] is True


async def test_a_bad_token_on_a_public_endpoint_is_401_not_anonymous(client, make_event):
    await make_event()

    response = await client.get(EVENTS, headers={"Authorization": "Bearer expired-or-garbage"})

    assert response.status_code == 401


async def test_saved_list_uses_the_normal_filters_and_cursor(attendee_client, make_event, make_organizer):
    organizer = await make_organizer()
    for day in range(1, 5):
        event = await make_event(f"Day {day}", organizer=organizer, starts_in=timedelta(days=day))
        await attendee_client.put(f"{SAVED}/{event.id}")

    page_1 = (await attendee_client.get(SAVED, params={"limit": 3})).json()
    page_2 = (await attendee_client.get(SAVED, params={"limit": 3, "cursor": page_1["nextCursor"]})).json()
    searched = (await attendee_client.get(SAVED, params={"q": "day 4"})).json()

    assert [i["title"] for i in page_1["items"] + page_2["items"]] == ["Day 1", "Day 2", "Day 3", "Day 4"]
    assert [i["title"] for i in searched["items"]] == ["Day 4"]


async def test_bookmarks(client, attendee_client, make_event):
    event = await make_event(sessions=3)
    sessions = (await client.get(f"{EVENTS}/{event.id}/sessions")).json()
    second = sessions[1]["id"]

    assert (await attendee_client.put(f"{BOOKMARKS}/{second}")).status_code == 204
    assert (await attendee_client.put(f"{BOOKMARKS}/{second}")).status_code == 204

    flags = [s["isBookmarked"] for s in (await attendee_client.get(f"{EVENTS}/{event.id}/sessions")).json()]
    assert flags == [False, True, False]
    assert [s["isBookmarked"] for s in (await client.get(f"{EVENTS}/{event.id}/sessions")).json()] == [False] * 3

    agenda = (await attendee_client.get(BOOKMARKS)).json()
    assert [(s["title"], s["eventTitle"], s["isBookmarked"]) for s in agenda] == [
        ("Session 2", "Android Builders Connect", True)
    ]

    assert (await attendee_client.delete(f"{BOOKMARKS}/{second}")).status_code == 204
    assert (await attendee_client.get(BOOKMARKS)).json() == []
    assert (await attendee_client.put(f"{BOOKMARKS}/{uuid.uuid4()}")).status_code == 404


async def test_flags_cost_one_query_per_page_not_per_event(attendee_client, make_event, make_organizer):
    """isSaved for a page of 1 or 8 events: the same number of queries."""
    statements: list[str] = []

    def count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async def queries_for_list() -> int:
        statements.clear()
        sqlalchemy_event.listen(test_engine.sync_engine, "before_cursor_execute", count)
        try:
            response = await attendee_client.get(EVENTS)
        finally:
            sqlalchemy_event.remove(test_engine.sync_engine, "before_cursor_execute", count)
        assert response.status_code == 200
        return len(statements)

    organizer = await make_organizer()
    first = await make_event("Event 0", organizer=organizer, starts_in=timedelta(days=1))
    await attendee_client.put(f"{SAVED}/{first.id}")
    with_one = await queries_for_list()

    for day in range(2, 9):
        event = await make_event(f"Event {day}", organizer=organizer, starts_in=timedelta(days=day))
        await attendee_client.put(f"{SAVED}/{event.id}")
    with_eight = await queries_for_list()

    # user (auth) + events JOIN organizers + ticket types + saved flags + rsvped flags (Phase 5)
    assert with_one == with_eight == 5
