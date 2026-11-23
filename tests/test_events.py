"""
Tests for the public event endpoints (Phase 1).

Every test is `async def`, and every request is awaited:
    response = await client.get("/api/v1/events")
"""

import uuid
from datetime import UTC, datetime, timedelta

from app.models import EventCategory, EventStatus, LocationType, TicketKind

EVENTS = "/api/v1/events"


def titles(response) -> list[str]:
    result = []
    for item in response.json()["items"]:
        result.append(item["title"])
    return result


async def test_lists_published_upcoming_events_soonest_first(client, make_event, make_organizer):
    organizer = await make_organizer()
    await make_event("Later", organizer=organizer, starts_in=timedelta(days=9))
    await make_event("Sooner", organizer=organizer, starts_in=timedelta(days=1))

    response = await client.get(EVENTS)

    assert response.status_code == 200
    assert titles(response) == ["Sooner", "Later"]
    assert response.json()["total"] == 2


async def test_drafts_cancelled_and_past_events_are_hidden(client, make_event, make_organizer):
    organizer = await make_organizer()
    await make_event("Visible", organizer=organizer)
    await make_event("Draft", organizer=organizer, status=EventStatus.DRAFT)
    await make_event("Cancelled", organizer=organizer, status=EventStatus.CANCELLED)
    await make_event("Last week", organizer=organizer, starts_in=timedelta(days=-7))

    response = await client.get(EVENTS)

    assert titles(response) == ["Visible"]


async def test_an_event_happening_right_now_is_still_listed(client, make_event):
    await make_event("Started an hour ago", starts_in=timedelta(hours=-1), hours=3)

    assert titles(await client.get(EVENTS)) == ["Started an hour ago"]


async def test_include_past_shows_finished_events_but_never_drafts(client, make_event, make_organizer):
    organizer = await make_organizer()
    await make_event("Last week", organizer=organizer, starts_in=timedelta(days=-7))
    await make_event("Old draft", organizer=organizer, starts_in=timedelta(days=-7), status=EventStatus.DRAFT)

    response = await client.get(EVENTS, params={"includePast": "true"})

    assert titles(response) == ["Last week"]


async def test_calculated_fields(client, make_event):
    """priceType, attendeeCount and seatsLeft come from the ticket types."""
    await make_event(
        tickets=[(TicketKind.STANDARD, "49.00", 120, 80), (TicketKind.VIP, "149.00", 20, 16)],
    )

    item = (await client.get(EVENTS)).json()["items"][0]

    assert item["priceType"] == "PAID"
    assert item["attendeeCount"] == 96  # 80 + 16
    assert item["seatsLeft"] == 44  # 40 + 4


async def test_free_event_and_event_without_tickets_are_free(client, make_event, make_organizer):
    organizer = await make_organizer()
    await make_event("Free", organizer=organizer, tickets=[(TicketKind.FREE, "0.00", 50, 0)])
    await make_event("No tickets yet", organizer=organizer, starts_in=timedelta(days=3), tickets=[])

    items = (await client.get(EVENTS)).json()["items"]

    assert items[0]["priceType"] == "FREE"
    assert items[1]["priceType"] == "FREE"
    assert items[1]["seatsLeft"] == 0


async def test_filters(client, make_event, make_organizer):
    organizer = await make_organizer()
    await make_event("Android", organizer=organizer, category=EventCategory.TECHNOLOGY, is_featured=True)
    # A different start time from "Android": events starting in the SAME second
    # are ordered by their random UUID, which made this test flaky once.
    await make_event(
        "Concert", organizer=organizer, category=EventCategory.MUSIC, city="Oakland", starts_in=timedelta(days=3)
    )
    await make_event(
        "Webinar",
        organizer=organizer,
        category=EventCategory.TECHNOLOGY,
        location_type=LocationType.ONLINE,
        city=None,
        starts_in=timedelta(days=20),
    )

    assert titles(await client.get(EVENTS, params={"category": "MUSIC"})) == ["Concert"]
    assert titles(await client.get(EVENTS, params={"city": "  oakland "})) == ["Concert"]
    assert titles(await client.get(EVENTS, params={"featured": "true"})) == ["Android"]

    in_ten_days = (datetime.now(UTC) + timedelta(days=10)).isoformat()
    assert titles(await client.get(EVENTS, params={"from": in_ten_days})) == ["Webinar"]
    assert titles(await client.get(EVENTS, params={"to": in_ten_days})) == ["Android", "Concert"]


async def test_a_time_without_a_time_zone_is_rejected(client):
    response = await client.get(EVENTS, params={"from": "2026-12-01T00:00:00"})

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert body["errors"][0]["field"] == "from"


async def test_paging(client, make_event, make_organizer):
    organizer = await make_organizer()
    for day in range(1, 6):
        await make_event(f"Day {day}", organizer=organizer, starts_in=timedelta(days=day))

    response = await client.get(EVENTS, params={"limit": 2, "offset": 2})

    body = response.json()
    assert titles(response) == ["Day 3", "Day 4"]
    assert (body["total"], body["limit"], body["offset"]) == (5, 2, 2)
    assert (await client.get(EVENTS, params={"limit": 101})).status_code == 422


async def test_event_detail(client, make_event):
    event = await make_event(
        tickets=[(TicketKind.VIP, "149.00", 20, 16), (TicketKind.STANDARD, "49.00", 120, 80)],
        meeting_url="https://example.com/secret-link",
    )

    response = await client.get(f"{EVENTS}/{event.id}")

    assert response.status_code == 200
    body = response.json()
    assert body["title"] == "Android Builders Connect"
    assert body["description"] == "An evening of Kotlin and Compose."
    assert body["address"] == "88 Market Street"
    # Cheapest first; money as STRINGS with 2 decimals.
    assert [(t["kind"], t["price"], t["seatsLeft"]) for t in body["ticketTypes"]] == [
        ("STANDARD", "49.00", 40),
        ("VIP", "149.00", 4),
    ]
    assert body["organizer"]["bio"] == "Android meetups."
    assert body["organizer"]["upcomingEventCount"] == 1
    # Times in UTC.
    assert body["startsAt"].endswith("Z")
    # The online link is for ticket holders only.
    assert "meetingUrl" not in body
    assert "secret-link" not in response.text


async def test_detail_of_draft_unknown_and_malformed_ids(client, make_event):
    draft = await make_event(status=EventStatus.DRAFT)

    assert (await client.get(f"{EVENTS}/{draft.id}")).status_code == 404
    missing = await client.get(f"{EVENTS}/{uuid.uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["code"] == "NOT_FOUND"
    assert (await client.get(f"{EVENTS}/not-a-uuid")).status_code == 422


async def test_sessions_in_time_order(client, make_event):
    event = await make_event(sessions=3)

    response = await client.get(f"{EVENTS}/{event.id}/sessions")

    assert response.status_code == 200
    sessions = response.json()
    assert [s["title"] for s in sessions] == ["Session 1", "Session 2", "Session 3"]
    assert sessions[0]["speakerName"] == "Maya Chen"


async def test_sessions_of_a_draft_are_hidden(client, make_event):
    draft = await make_event(status=EventStatus.DRAFT, sessions=2)

    assert (await client.get(f"{EVENTS}/{draft.id}/sessions")).status_code == 404
