"""
Tests for discovery (Phase 4): full-text search, filters, cursor paging, and
the async rule "one session = one query at a time".
"""

import asyncio
import base64
from datetime import timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import InvalidRequestError

from app.models import EventCategory, LocationType, Organizer, TicketKind
from tests.conftest import TestSessionLocal

EVENTS = "/api/v1/events"


def titles(response) -> list[str]:
    result = []
    for item in response.json()["items"]:
        result.append(item["title"])
    return result


async def search(client, q: str) -> list[str]:
    response = await client.get(EVENTS, params={"q": q})
    assert response.status_code == 200, response.text
    return titles(response)


# ------------------------------------------------------------------ search


@pytest.fixture
async def catalog(make_event, make_organizer):
    """A small catalog, one event per day so the expected order is unambiguous."""
    guild = await make_organizer("Mobile Craft Guild")
    yard = await make_organizer("Sound Yard")
    await make_event(
        "Android Builders Connect",
        organizer=guild,
        description="Kotlin, Compose and architecture for shipping reliable apps.",
        starts_in=timedelta(days=1),
    )
    await make_event(
        "Learning Habits Workshop",
        organizer=guild,
        description="Build sustainable study systems.",
        category=EventCategory.EDUCATION,
        location_type=LocationType.ONLINE,
        city=None,
        venue_name=None,
        starts_in=timedelta(days=2),
    )
    await make_event(
        "Live Music in the Park",
        organizer=yard,
        description="Local bands and food stalls.",
        category=EventCategory.MUSIC,
        city="Oakland",
        venue_name="Riverside Lawn",
        tickets=[(TicketKind.STANDARD, "15.00", 300, 10)],
        starts_in=timedelta(days=3),
    )


async def test_search_matches_words_not_letters(client, catalog):
    # Stemming: "workshops" and "workshop" are the same word to PostgreSQL.
    assert await search(client, "workshops") == ["Learning Habits Workshop"]
    # Any capitalisation, and words from the description.
    assert await search(client, "KOTLIN") == ["Android Builders Connect"]
    # Several words = all of them must match (in any field).
    assert await search(client, "android architecture") == ["Android Builders Connect"]
    assert await search(client, "android bands") == []


async def test_search_finds_place_and_organizer(client, catalog):
    assert await search(client, "oakland") == ["Live Music in the Park"]
    assert await search(client, "riverside") == ["Live Music in the Park"]
    # The organizer's name lives in another table.
    assert await search(client, "guild") == ["Android Builders Connect", "Learning Habits Workshop"]


async def test_web_style_search_syntax(client, catalog):
    assert await search(client, '"music in the park"') == ["Live Music in the Park"]
    assert await search(client, "guild -android") == ["Learning Habits Workshop"]
    assert await search(client, "android or music") == ["Android Builders Connect", "Live Music in the Park"]
    # Odd input never causes a 500 (websearch_to_tsquery doesn't raise syntax errors).
    assert await search(client, "&& (( !! ::") == []


async def test_all_words_are_judged_per_event(client, catalog):
    """
    One search document per event: "guild" (organizer) + "kotlin" (description)
    finds the event that has both. A first version matched the organizer's
    name separately, so this returned nothing and "guild -android" returned
    the Android event.
    """
    assert await search(client, "guild kotlin") == ["Android Builders Connect"]


async def test_renaming_an_organizer_updates_search(client, organizer_client, make_event):
    async with TestSessionLocal() as session:
        mine = await session.scalar(select(Organizer).where(Organizer.name == "Test Organizer"))
    await make_event("Compose Night", organizer=mine)

    response = await organizer_client.patch("/api/v1/organizer/profile", json={"name": "Jetpack Friends"})

    assert response.status_code == 200
    assert await search(client, "jetpack") == ["Compose Night"]
    assert await search(client, "test organizer") == []


async def test_search_combines_with_filters(client, catalog):
    response = await client.get(EVENTS, params={"q": "guild", "location": "ONLINE"})

    assert titles(response) == ["Learning Habits Workshop"]


async def test_price_and_location_filters(client, catalog):
    assert titles(await client.get(EVENTS, params={"price": "PAID"})) == ["Live Music in the Park"]
    assert titles(await client.get(EVENTS, params={"price": "FREE"})) == [
        "Android Builders Connect",
        "Learning Habits Workshop",
    ]
    assert titles(await client.get(EVENTS, params={"location": "ONLINE"})) == ["Learning Habits Workshop"]


async def test_search_index_is_kept_up_to_date(client, db, make_event):
    """search_vector is GENERATED: an UPDATE of the title is searchable at once."""
    event = await make_event("Old name")
    await db.execute(text("UPDATE events SET title = 'Robotics Night' WHERE id = :id"), {"id": event.id})
    await db.commit()

    assert await search(client, "robotics") == ["Robotics Night"]
    assert await search(client, "old") == []


# ----------------------------------------------------------- cursor paging


async def test_cursor_walks_every_event_exactly_once(client, make_event, make_organizer):
    organizer = await make_organizer()
    for day in range(1, 8):
        await make_event(f"Day {day}", organizer=organizer, starts_in=timedelta(days=day))

    seen = []
    cursor = None
    pages = 0
    while True:
        params = {"limit": 3}
        if cursor is not None:
            params["cursor"] = cursor
        body = (await client.get(EVENTS, params=params)).json()
        for item in body["items"]:
            seen.append(item["title"])
        pages += 1
        cursor = body["nextCursor"]
        if cursor is None:
            break

    assert seen == [f"Day {day}" for day in range(1, 8)]
    assert pages == 3  # 3 + 3 + 1


async def test_cursor_is_not_confused_by_a_new_event(client, make_event, make_organizer):
    """
    THE reason for cursors. Page 1 is read, then an EARLIER event is published.
    With offset paging, page 2 (offset=2) would repeat "Day 2". The cursor
    remembers WHERE we were, not how many we skipped.
    """
    organizer = await make_organizer()
    for day in (2, 3, 4, 5):
        await make_event(f"Day {day}", organizer=organizer, starts_in=timedelta(days=day))

    page_1 = (await client.get(EVENTS, params={"limit": 2})).json()
    await make_event("Day 1 (new)", organizer=organizer, starts_in=timedelta(days=1))
    page_2 = (await client.get(EVENTS, params={"limit": 2, "cursor": page_1["nextCursor"]})).json()

    assert [i["title"] for i in page_1["items"]] == ["Day 2", "Day 3"]
    assert [i["title"] for i in page_2["items"]] == ["Day 4", "Day 5"]  # no repeat, no gap


async def test_same_start_time_is_ordered_by_id_across_pages(client, make_event, make_organizer):
    """Five events at the SAME moment: (starts_at, id) still gives each a unique place."""
    organizer = await make_organizer()
    created = []
    for number in range(5):
        event = await make_event(f"Twin {number}", organizer=organizer, starts_in=timedelta(days=4))
        created.append(event)
    # Same second for all (make_event rounds to whole seconds, created within ms).
    starts = {event.starts_at for event in created}
    if len(starts) != 1:
        pytest.skip("Events didn't land in the same second; nothing to test.")

    first = (await client.get(EVENTS, params={"limit": 2})).json()
    second = (await client.get(EVENTS, params={"limit": 2, "cursor": first["nextCursor"]})).json()
    third = (await client.get(EVENTS, params={"limit": 2, "cursor": second["nextCursor"]})).json()

    ids = [i["id"] for i in first["items"] + second["items"] + third["items"]]
    assert sorted(ids) == sorted(str(e.id) for e in created)
    assert len(set(ids)) == 5
    assert third["nextCursor"] is None


async def test_a_broken_cursor_is_a_422(client):
    garbage = await client.get(EVENTS, params={"cursor": "not-a-cursor"})
    almost = base64.urlsafe_b64encode(b'{"s": "yesterday", "i": "x"}').decode()
    wrong_content = await client.get(EVENTS, params={"cursor": almost})

    assert garbage.status_code == wrong_content.status_code == 422
    assert garbage.json()["errors"][0]["field"] == "cursor"


# ------------------------------------------------------ the async rule


async def test_two_queries_at_once_on_one_session_are_refused():
    """
    Phase 1's rule, PROVED: one AsyncSession = one connection = one query at
    a time. Two concurrent queries on the same session are refused by
    SQLAlchemy rather than mixing up two conversations on one connection.

    TaskGroup, not gather (found while writing this test): when one task of
    asyncio.gather fails, gather does NOT cancel the others. The first query
    kept running, and closing the session under it failed with
    IllegalStateChangeError. A TaskGroup cancels the siblings and WAITS for
    them before raising, so nothing is left running. Errors come out wrapped
    in an ExceptionGroup.
    """
    async with TestSessionLocal() as session:
        with pytest.raises(ExceptionGroup) as caught:
            async with asyncio.TaskGroup() as group:
                group.create_task(session.execute(text("SELECT pg_sleep(0.1)")))
                group.create_task(session.execute(text("SELECT pg_sleep(0.1)")))

    assert caught.group_contains(InvalidRequestError)
