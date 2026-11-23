"""Tests for the public organizer endpoints (Phase 1)."""

import uuid
from datetime import timedelta

from app.models import EventStatus

ORGANIZERS = "/api/v1/organizers"


async def test_organizer_profile_counts_only_upcoming_published_events(client, make_organizer, make_event):
    organizer = await make_organizer("Design Loop", avatar_url="https://example.com/design-loop.png")
    await make_event("Upcoming 1", organizer=organizer)
    await make_event("Upcoming 2", organizer=organizer, starts_in=timedelta(days=5))
    await make_event("Draft", organizer=organizer, status=EventStatus.DRAFT)
    await make_event("Past", organizer=organizer, starts_in=timedelta(days=-5))

    response = await client.get(f"{ORGANIZERS}/{organizer.id}")

    assert response.status_code == 200
    assert response.json() == {
        "id": str(organizer.id),
        "name": "Design Loop",
        "bio": "Android meetups.",
        "avatarUrl": "https://example.com/design-loop.png",
        "upcomingEventCount": 2,
    }


async def test_organizer_events_are_only_theirs(client, make_organizer, make_event):
    mine = await make_organizer("Mine")
    theirs = await make_organizer("Theirs")
    await make_event("My event", organizer=mine)
    await make_event("Their event", organizer=theirs)

    response = await client.get(f"{ORGANIZERS}/{mine.id}/events")

    assert [item["title"] for item in response.json()["items"]] == ["My event"]


async def test_unknown_organizer_is_404(client):
    unknown = uuid.uuid4()

    assert (await client.get(f"{ORGANIZERS}/{unknown}")).status_code == 404
    # An empty list would hide a wrong id; a 404 says so.
    assert (await client.get(f"{ORGANIZERS}/{unknown}/events")).status_code == 404
