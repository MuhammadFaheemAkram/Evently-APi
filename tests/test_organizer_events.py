"""
Tests for the organizer's event management (Phase 3): the state machine,
ownership, the publish checklist, ticket type and session rules, a race, and
the N+1 query check.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import select

from app.models import EventStatus, Organizer, TicketKind, UserRole
from app.repositories import OrganizerEventRepository
from tests.conftest import TestSessionLocal, bearer, create_user, login, make_client, test_engine

MY_EVENTS = "/api/v1/organizer/events"


def in_days(days: float) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).replace(microsecond=0).isoformat()


def draft_body(**overrides) -> dict:
    """A complete in-person event starting in 10 days, 3 hours long."""
    body = {
        "title": "Kotlin Coroutines Deep Dive",
        "description": "Structured concurrency, Flows and testing.",
        "category": "TECHNOLOGY",
        "startsAt": in_days(10),
        "endsAt": in_days(10.125),
        "locationType": "OFFLINE",
        "venueName": "Innovation Hub",
        "address": "88 Market Street",
        "city": "San Francisco",
    }
    body.update(overrides)
    return body


async def create_draft(client, **overrides) -> dict:
    response = await client.post(MY_EVENTS, json=draft_body(**overrides))
    assert response.status_code == 201, response.text
    return response.json()


async def add_ticket(client, event_id: str, kind="STANDARD", price="25.00", capacity=100) -> dict:
    response = await client.post(
        f"{MY_EVENTS}/{event_id}/ticket-types", json={"kind": kind, "price": price, "capacity": capacity}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def publish(client, event_id: str):
    return await client.post(f"{MY_EVENTS}/{event_id}/publish")


async def create_published(client, **overrides) -> dict:
    event = await create_draft(client, **overrides)
    await add_ticket(client, event["id"])
    response = await publish(client, event["id"])
    assert response.status_code == 200, response.text
    return response.json()


async def my_organizer() -> Organizer:
    async with TestSessionLocal() as session:
        return await session.scalar(select(Organizer).where(Organizer.name == "Test Organizer"))


@pytest.fixture
async def other_organizer_client(client):
    """A second organizer, for ownership tests."""
    user = await create_user("rival@example.com", role=UserRole.ORGANIZER)
    async with TestSessionLocal() as session:
        session.add(Organizer(name="Rival Events", user_id=user.id))
        await session.commit()
    tokens = await login(client, "rival@example.com")
    async with make_client(bearer(tokens)) as rival:
        yield rival


# -------------------------------------------------------------- basics


async def test_create_a_draft_which_the_public_cannot_see(client, organizer_client):
    event = await create_draft(organizer_client)

    assert event["status"] == "DRAFT"
    assert event["publishedAt"] is None
    assert event["ticketTypes"] == [] and event["sessions"] == []
    assert (await client.get(f"/api/v1/events/{event['id']}")).status_code == 404
    assert (await client.get("/api/v1/events")).json()["items"] == []


async def test_create_validation(organizer_client):
    past = await organizer_client.post(MY_EVENTS, json=draft_body(startsAt=in_days(-1), endsAt=in_days(-0.9)))
    backwards = await organizer_client.post(MY_EVENTS, json=draft_body(endsAt=in_days(9)))
    featured = await organizer_client.post(MY_EVENTS, json=draft_body(isFeatured=True))

    assert past.status_code == 422 and past.json()["code"] == "BUSINESS_RULE"
    assert backwards.status_code == 422 and backwards.json()["code"] == "VALIDATION_ERROR"
    assert featured.status_code == 422  # organizers can't feature their own events


async def test_only_organizers_have_events(attendee_client, admin_client):
    assert (await attendee_client.get(MY_EVENTS)).status_code == 403
    assert (await admin_client.post(MY_EVENTS, json=draft_body())).status_code == 403


# --------------------------------------------------- the publish checklist


async def test_publish_lists_everything_that_is_missing(organizer_client):
    event = await create_draft(organizer_client, description="", venueName=None, address=None, city=None)

    response = await publish(organizer_client, event["id"])

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "BUSINESS_RULE"
    fields = sorted(error["field"] for error in body["errors"])
    assert fields == ["address", "city", "description", "ticketTypes", "venueName"]


async def test_online_event_needs_a_meeting_link(organizer_client):
    event = await create_draft(organizer_client, locationType="ONLINE", venueName=None, address=None, city=None)
    await add_ticket(organizer_client, event["id"], kind="FREE", price="0")

    response = await publish(organizer_client, event["id"])

    assert [error["field"] for error in response.json()["errors"]] == ["meetingUrl"]


async def test_publish_makes_it_public(client, organizer_client):
    event = await create_published(organizer_client)

    assert event["status"] == "PUBLISHED"
    assert event["publishedAt"] is not None
    public = await client.get(f"/api/v1/events/{event['id']}")
    assert public.status_code == 200
    assert public.json()["organizer"]["name"] == "Test Organizer"


# ------------------------------------------------------ the state machine


async def test_state_machine(client, organizer_client):
    draft = await create_draft(organizer_client)
    published = await create_published(organizer_client, title="Published one")

    # Refused transitions: 409, and nothing changes.
    assert (await publish(organizer_client, published["id"])).status_code == 409
    cancel_draft = await organizer_client.post(f"{MY_EVENTS}/{draft['id']}/cancel", json={"reason": "x"})
    assert cancel_draft.status_code == 409
    assert (await organizer_client.delete(f"{MY_EVENTS}/{published['id']}")).status_code == 409

    # Allowed: cancel the published event...
    cancelled = await organizer_client.post(f"{MY_EVENTS}/{published['id']}/cancel", json={"reason": "Venue flooded"})
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    assert cancelled.json()["cancellationReason"] == "Venue flooded"
    assert (await client.get(f"/api/v1/events/{published['id']}")).status_code == 404
    # ...which is now read-only, and final.
    assert (await organizer_client.patch(f"{MY_EVENTS}/{published['id']}", json={"title": "New"})).status_code == 409
    assert (await publish(organizer_client, published["id"])).status_code == 409

    # Allowed: delete the draft.
    assert (await organizer_client.delete(f"{MY_EVENTS}/{draft['id']}")).status_code == 204
    assert (await organizer_client.get(f"{MY_EVENTS}/{draft['id']}")).status_code == 404


async def test_publish_and_delete_at_the_same_moment(organizer_client, monkeypatch):
    """
    "Check, then act" race: both requests check "is it a DRAFT?". The row
    lock makes them take turns, so the event ends up EITHER published OR
    deleted, never deleted while published (200 + 204).

    FORCING THE RACE: in-process, the two requests rarely overlap: publish
    usually finishes before delete even reads the row, and the test passed
    20/20 with the lock switched OFF. So we widen the gap between "check"
    and "act" with a 0.2 s pause right after loading (a slow request). Now,
    without the lock, both requests read DRAFT, and the test fails every time.
    With the lock, the second request's SELECT ... FOR UPDATE waits until the
    first commits, then sees the new state.
    """
    original_get_owned = OrganizerEventRepository.get_owned

    async def slow_get_owned(self, organizer_id, event_id, lock=False):
        event = await original_get_owned(self, organizer_id, event_id, lock=lock)
        if lock:
            await asyncio.sleep(0.2)  # the other request runs meanwhile
        return event

    event = await create_draft(organizer_client)
    await add_ticket(organizer_client, event["id"])
    monkeypatch.setattr(OrganizerEventRepository, "get_owned", slow_get_owned)

    responses = await asyncio.gather(
        publish(organizer_client, event["id"]),
        organizer_client.delete(f"{MY_EVENTS}/{event['id']}"),
    )

    publish_status, delete_status = responses[0].status_code, responses[1].status_code
    assert (publish_status, delete_status) in [(200, 409), (404, 204)]


async def test_list_my_events_by_status(organizer_client):
    await create_draft(organizer_client, title="Draft A")
    await create_published(organizer_client, title="Live B", startsAt=in_days(12), endsAt=in_days(12.1))

    everything = (await organizer_client.get(MY_EVENTS)).json()
    drafts = (await organizer_client.get(MY_EVENTS, params={"status": "DRAFT"})).json()

    assert [e["title"] for e in everything] == ["Draft A", "Live B"]
    assert [e["title"] for e in drafts] == ["Draft A"]
    assert everything[1]["ticketTypeCount"] == 1 and everything[1]["seatsLeft"] == 100


# ------------------------------------------------------------- ownership


async def test_another_organizers_event_is_404(organizer_client, other_organizer_client):
    event = await create_draft(organizer_client)
    path = f"{MY_EVENTS}/{event['id']}"

    assert (await other_organizer_client.get(path)).status_code == 404
    assert (await other_organizer_client.patch(path, json={"title": "Mine now"})).status_code == 404
    assert (await other_organizer_client.post(f"{path}/publish")).status_code == 404
    assert (await other_organizer_client.delete(path)).status_code == 404
    assert (await other_organizer_client.post(f"{path}/ticket-types", json={"kind": "FREE", "price": 0, "capacity": 5})).status_code == 404
    assert (await other_organizer_client.get(MY_EVENTS)).json() == []
    # And the real owner still has it, unchanged.
    assert (await organizer_client.get(path)).json()["title"] == "Kotlin Coroutines Deep Dive"


# ---------------------------------------------------------------- editing


async def test_patch_checks_the_merged_event(organizer_client):
    event = await create_draft(organizer_client)
    path = f"{MY_EVENTS}/{event['id']}"

    # Only endsAt sent: the schema can't compare it, the service can.
    backwards = await organizer_client.patch(path, json={"endsAt": in_days(9)})
    assert backwards.status_code == 422

    updated = await organizer_client.patch(path, json={"title": "Renamed", "bannerUrl": "https://example.com/b.jpg"})
    assert updated.status_code == 200
    assert updated.json()["title"] == "Renamed"
    assert updated.json()["updatedAt"] is not None

    cleared = await organizer_client.patch(path, json={"bannerUrl": None, "title": None})
    assert cleared.json()["bannerUrl"] is None
    assert cleared.json()["title"] == "Renamed"  # required field: null ignored


async def test_a_published_event_must_stay_complete(organizer_client):
    event = await create_published(organizer_client)

    response = await organizer_client.patch(f"{MY_EVENTS}/{event['id']}", json={"city": None})

    assert response.status_code == 422
    assert response.json()["errors"][0]["field"] == "city"


async def test_a_started_event_cannot_be_edited(organizer_client, make_event):
    organizer = await my_organizer()
    started = await make_event("Happening now", organizer=organizer, starts_in=timedelta(hours=-1))

    response = await organizer_client.patch(f"{MY_EVENTS}/{started.id}", json={"title": "Too late"})

    assert response.status_code == 409


# ------------------------------------------------------------ ticket types


async def test_ticket_type_rules(organizer_client):
    event = await create_draft(organizer_client)
    base = f"{MY_EVENTS}/{event['id']}/ticket-types"

    standard = await add_ticket(organizer_client, event["id"])
    assert standard["seatsLeft"] == 100 and standard["sold"] == 0

    duplicate = await organizer_client.post(base, json={"kind": "STANDARD", "price": "30.00", "capacity": 10})
    free_with_price = await organizer_client.post(base, json={"kind": "FREE", "price": "5.00", "capacity": 10})
    paid_for_nothing = await organizer_client.post(base, json={"kind": "VIP", "price": "0", "capacity": 10})
    assert duplicate.status_code == 409
    assert free_with_price.status_code == 422
    assert paid_for_nothing.status_code == 422

    changed = await organizer_client.patch(f"{base}/{standard['id']}", json={"price": "30.00", "capacity": 150})
    assert (changed.json()["price"], changed.json()["capacity"]) == ("30.00", 150)


async def test_sold_tickets_protect_price_capacity_and_deletion(organizer_client, make_event):
    organizer = await my_organizer()
    event = await make_event(
        "Selling", organizer=organizer, tickets=[(TicketKind.STANDARD, "25.00", 100, 40)], starts_in=timedelta(days=5)
    )
    ticket_type_id = event.ticket_types[0].id
    path = f"{MY_EVENTS}/{event.id}/ticket-types/{ticket_type_id}"

    below_sold = await organizer_client.patch(path, json={"capacity": 39})
    new_price = await organizer_client.patch(path, json={"price": "20.00"})
    delete_sold = await organizer_client.delete(path)

    assert below_sold.status_code == 422 and "40" in below_sold.json()["detail"]
    assert new_price.status_code == 409
    assert delete_sold.status_code == 409
    assert (await organizer_client.patch(path, json={"capacity": 40})).status_code == 200  # exactly sold: fine


async def test_a_published_event_keeps_at_least_one_ticket_type(organizer_client):
    event = await create_published(organizer_client)
    only_ticket = event["ticketTypes"][0]["id"]

    response = await organizer_client.delete(f"{MY_EVENTS}/{event['id']}/ticket-types/{only_ticket}")

    assert response.status_code == 422


# ---------------------------------------------------------------- sessions


async def test_sessions_must_fit_inside_the_event(client, organizer_client):
    event = await create_published(organizer_client)
    base = f"{MY_EVENTS}/{event['id']}/sessions"
    starts_at = datetime.fromisoformat(event["startsAt"])

    def session_body(title: str, start_minutes: int, minutes: int) -> dict:
        start = starts_at + timedelta(minutes=start_minutes)
        return {"title": title, "startsAt": start.isoformat(), "endsAt": (start + timedelta(minutes=minutes)).isoformat()}

    second = await organizer_client.post(base, json=session_body("Talk", 60, 45))
    first = await organizer_client.post(base, json=session_body("Welcome", 0, 30))
    too_late = await organizer_client.post(base, json=session_body("After party", 170, 60))
    assert (second.status_code, first.status_code, too_late.status_code) == (201, 201, 422)

    # The public agenda shows them in time order.
    agenda = (await client.get(f"/api/v1/events/{event['id']}/sessions")).json()
    assert [s["title"] for s in agenda] == ["Welcome", "Talk"]

    # Shrinking the event so that "Talk" would fall outside: refused.
    shrink = await organizer_client.patch(
        f"{MY_EVENTS}/{event['id']}", json={"endsAt": (starts_at + timedelta(minutes=45)).isoformat()}
    )
    assert shrink.status_code == 422

    renamed = await organizer_client.patch(f"{base}/{second.json()['id']}", json={"title": "Keynote", "speakerName": "Maya"})
    assert (renamed.json()["title"], renamed.json()["speakerName"]) == ("Keynote", "Maya")
    assert (await organizer_client.delete(f"{base}/{first.json()['id']}")).status_code == 204


# --------------------------------------------------------- N+1 queries


async def test_listing_uses_the_same_number_of_queries_for_1_or_6_events(organizer_client):
    """
    selectinload: 1 query for the events + 1 for ALL their ticket types + 1
    for ALL their sessions, whatever the number of events. The count must
    not grow with N (lazy loading would give 1 + 2N).
    """
    statements: list[str] = []

    def count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async def queries_for_listing() -> int:
        statements.clear()
        # The listener lives on the SYNC engine inside the async one: SQLAlchemy's
        # async layer drives the same core underneath.
        sqlalchemy_event.listen(test_engine.sync_engine, "before_cursor_execute", count)
        try:
            response = await organizer_client.get(MY_EVENTS)
        finally:
            sqlalchemy_event.remove(test_engine.sync_engine, "before_cursor_execute", count)
        assert response.status_code == 200
        return len(statements)

    event = await create_draft(organizer_client)
    await add_ticket(organizer_client, event["id"])
    with_one = await queries_for_listing()

    for day in range(5):
        more = await create_draft(organizer_client, title=f"Event {day}", startsAt=in_days(20 + day), endsAt=in_days(20.1 + day))
        await add_ticket(organizer_client, more["id"])
    with_six = await queries_for_listing()

    assert with_one == with_six
    # Exactly 5: user + organizer (the auth chain) + events + ticket types + sessions.
    assert with_six == 5, with_six
