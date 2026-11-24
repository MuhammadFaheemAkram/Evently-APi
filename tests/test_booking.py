"""
Tests for RSVPs and tickets (Phase 5): booking rules, the overselling race,
double taps, idempotency keys, cancelling, check-in and the RSVP flags.

Many tests need MANY users at once. Logging each one in would hash a password
~100 times, so `make_users` inserts users directly and signs their access
tokens with create_access_token: the same token /auth/login would return.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.core.security import create_access_token
from app.models import EventStatus, LocationType, Organizer, Ticket, TicketKind, TicketStatus, TicketType, User
from app.repositories import TicketRepository
from tests.conftest import TestSessionLocal, test_password_hash

EVENTS = "/api/v1/events"
TICKETS = "/api/v1/me/tickets"


async def make_users(count: int, prefix: str = "fan") -> list[dict]:
    """Insert `count` users; return the Authorization header for each."""
    password_hash = await test_password_hash()
    users = []
    async with TestSessionLocal() as session:
        for number in range(count):
            user = User(email=f"{prefix}{number}@example.com", full_name=f"Fan {number}", hashed_password=password_hash)
            session.add(user)
            users.append(user)
        await session.commit()
    headers = []
    for user in users:
        headers.append({"Authorization": f"Bearer {create_access_token(user.id)}"})
    return headers


async def seats(ticket_type_id) -> tuple[int, int]:
    """(sold counter, number of active tickets) straight from the database."""
    async with TestSessionLocal() as session:
        sold = await session.scalar(select(TicketType.sold).where(TicketType.id == ticket_type_id))
        active = await session.scalar(
            select(func.count(Ticket.id)).where(
                Ticket.ticket_type_id == ticket_type_id, Ticket.status != TicketStatus.CANCELLED
            )
        )
    return sold, active


async def rsvp(client, event, headers=None, ticket_type_id=None, key=None, note=None):
    body = {"ticketTypeId": str(ticket_type_id or event.ticket_types[0].id)}
    if note is not None:
        body["attendeeNote"] = note
    all_headers = dict(headers or {})
    if key is not None:
        all_headers["Idempotency-Key"] = key
    return await client.post(f"{EVENTS}/{event.id}/rsvp", json=body, headers=all_headers)


# ------------------------------------------------------------------ basics


async def test_rsvp_creates_a_ticket(client, attendee_client, make_event):
    event = await make_event(
        location_type=LocationType.HYBRID,
        meeting_url="https://example.com/live/secret",
        tickets=[(TicketKind.STANDARD, "25.00", 50, 0)],
    )

    response = await rsvp(attendee_client, event, note="Vegetarian lunch please")

    assert response.status_code == 201
    ticket = response.json()
    assert ticket["status"] == "REGISTERED"
    assert len(ticket["code"]) >= 20
    assert ticket["attendeeNote"] == "Vegetarian lunch please"
    assert ticket["ticketType"]["kind"] == "STANDARD" and ticket["ticketType"]["price"] == "25.00"
    assert ticket["event"]["title"] == "Android Builders Connect"
    # The private link appears ON THE TICKET, never in the public event.
    assert ticket["meetingUrl"] == "https://example.com/live/secret"
    assert "secret" not in (await client.get(f"{EVENTS}/{event.id}")).text

    assert await seats(event.ticket_types[0].id) == (1, 1)
    detail = (await attendee_client.get(f"{EVENTS}/{event.id}")).json()
    assert detail["isRsvped"] is True and detail["seatsLeft"] == 49
    assert (await client.get(f"{EVENTS}/{event.id}")).json()["isRsvped"] is False


async def test_booking_rules(client, attendee_client, make_event, make_organizer):
    organizer = await make_organizer()
    event = await make_event(organizer=organizer)
    other_event = await make_event("Other", organizer=organizer, starts_in=timedelta(days=3))
    draft = await make_event("Draft", organizer=organizer, status=EventStatus.DRAFT)

    anonymous = await rsvp(client, event)
    unknown = await attendee_client.post(f"{EVENTS}/{uuid.uuid4()}/rsvp", json={"ticketTypeId": str(uuid.uuid4())})
    not_public = await rsvp(attendee_client, draft)
    wrong_type = await rsvp(attendee_client, event, ticket_type_id=other_event.ticket_types[0].id)
    first = await rsvp(attendee_client, event)
    second = await rsvp(attendee_client, event)

    assert anonymous.status_code == 401
    assert unknown.status_code == 404 and not_public.status_code == 404
    assert wrong_type.status_code == 422
    assert first.status_code == 201
    assert second.status_code == 409 and second.json()["code"] == "ALREADY_REGISTERED"


async def test_sold_out(client, make_event):
    event = await make_event(tickets=[(TicketKind.VIP, "99.00", 1, 0)])
    alice, bob = await make_users(2)

    assert (await rsvp(client, event, alice)).status_code == 201
    late = await rsvp(client, event, bob)

    assert late.status_code == 409
    assert late.json()["code"] == "SOLD_OUT"


async def test_registration_closes_when_the_event_starts(attendee_client, make_event):
    started = await make_event(starts_in=timedelta(minutes=-30), hours=3)

    response = await rsvp(attendee_client, started)

    assert response.status_code == 409
    assert response.json()["code"] == "REGISTRATION_CLOSED"


# ------------------------------------------------- THE concurrency tests


async def test_100_people_10_seats(client, make_event):
    """
    100 users book the same 10-seat ticket type AT THE SAME TIME.
    Exactly 10 succeed, 90 get SOLD_OUT, and the counter matches the tickets.
    """
    event = await make_event(tickets=[(TicketKind.STANDARD, "10.00", 10, 0)])
    users = await make_users(100)

    requests = []
    for headers in users:
        requests.append(rsvp(client, event, headers))
    responses = await asyncio.gather(*requests)

    statuses = [response.status_code for response in responses]
    assert statuses.count(201) == 10
    assert statuses.count(409) == 90
    assert {r.json()["code"] for r in responses if r.status_code == 409} == {"SOLD_OUT"}
    assert await seats(event.ticket_types[0].id) == (10, 10)


async def test_a_double_tap_books_once(client, make_event, monkeypatch):
    """
    The SAME user sends two bookings at once (no idempotency key). Both pass
    the friendly "already registered?" check (forced with a pause), both take
    a seat... and the partial unique index refuses the second ticket. Its
    transaction rolls back, INCLUDING its seat: sold ends at 1, not 2.
    """
    original_get_active = TicketRepository.get_active

    async def slow_get_active(self, user_id, event_id):
        found = await original_get_active(self, user_id, event_id)
        await asyncio.sleep(0.2)  # both requests pass the check before either inserts
        return found

    monkeypatch.setattr(TicketRepository, "get_active", slow_get_active)
    event = await make_event(tickets=[(TicketKind.STANDARD, "10.00", 10, 0)])
    (headers,) = await make_users(1)

    responses = await asyncio.gather(rsvp(client, event, headers), rsvp(client, event, headers))

    assert sorted(r.status_code for r in responses) == [201, 409]
    assert [r.json()["code"] for r in responses if r.status_code == 409] == ["ALREADY_REGISTERED"]
    assert await seats(event.ticket_types[0].id) == (1, 1)


# ---------------------------------------------------------- idempotency


async def test_a_retry_with_the_same_key_gets_the_same_answer(client, make_event):
    event = await make_event()
    (headers,) = await make_users(1)
    key = str(uuid.uuid4())

    first = await rsvp(client, event, headers, key=key)
    retry = await rsvp(client, event, headers, key=key)

    assert first.status_code == retry.status_code == 201
    assert retry.json() == first.json()  # the SAME ticket, not "already registered"
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert "Idempotent-Replayed" not in first.headers
    assert await seats(event.ticket_types[0].id) == (41, 1)  # 40 from the fixture + 1


async def test_the_same_key_for_a_different_request_is_422(client, make_event):
    event = await make_event()
    (headers,) = await make_users(1)
    key = str(uuid.uuid4())
    await rsvp(client, event, headers, key=key, note="first")

    response = await rsvp(client, event, headers, key=key, note="changed my mind")

    assert response.status_code == 422


async def test_keys_belong_to_one_user(client, make_event):
    event = await make_event()
    alice, bob = await make_users(2)
    key = "shared-key-123"

    assert (await rsvp(client, event, alice, key=key)).status_code == 201
    bobs = await rsvp(client, event, bob, key=key)

    assert bobs.status_code == 201  # a NEW booking for Bob, not Alice's replayed ticket
    assert "Idempotent-Replayed" not in bobs.headers


async def test_two_retries_at_the_same_moment_book_once(client, make_event, monkeypatch):
    """
    The app retries before the first attempt has finished. The second request's
    INSERT of the key WAITS for the first transaction; when that commits, the
    second sees the key taken and replays the stored answer. One booking.
    """
    original_claim = TicketRepository.claim_seat

    async def slow_claim(self, ticket_type_id):
        claimed = await original_claim(self, ticket_type_id)
        await asyncio.sleep(0.2)  # the retry arrives while we're still working
        return claimed

    monkeypatch.setattr(TicketRepository, "claim_seat", slow_claim)
    event = await make_event()
    (headers,) = await make_users(1)
    key = str(uuid.uuid4())

    responses = await asyncio.gather(rsvp(client, event, headers, key=key), rsvp(client, event, headers, key=key))

    assert [r.status_code for r in responses] == [201, 201]
    assert responses[0].json()["id"] == responses[1].json()["id"]
    assert await seats(event.ticket_types[0].id) == (41, 1)


async def test_a_failed_request_is_not_remembered(client, make_event):
    """Only successes are stored. SOLD_OUT rolls back the key too, so a retry really tries again."""
    event = await make_event(tickets=[(TicketKind.STANDARD, "10.00", 1, 1)])  # already full
    (headers,) = await make_users(1)
    key = str(uuid.uuid4())

    first = await rsvp(client, event, headers, key=key)
    async with TestSessionLocal() as session:
        ticket_type = await session.get(TicketType, event.ticket_types[0].id)
        ticket_type.capacity = 2  # a seat appears (the organizer raised the capacity)
        await session.commit()
    retry = await rsvp(client, event, headers, key=key)

    assert first.status_code == 409
    assert retry.status_code == 201


# ------------------------------------------------------------ cancelling


async def test_cancel_gives_the_seat_back_and_is_idempotent(attendee_client, make_event):
    event = await make_event(tickets=[(TicketKind.STANDARD, "10.00", 10, 0)])
    ticket = (await rsvp(attendee_client, event)).json()

    first = await attendee_client.post(f"{TICKETS}/{ticket['id']}/cancel")
    again = await attendee_client.post(f"{TICKETS}/{ticket['id']}/cancel")

    assert first.status_code == again.status_code == 200
    assert first.json()["status"] == "CANCELLED"
    assert first.json()["meetingUrl"] is None
    assert await seats(event.ticket_types[0].id) == (0, 0)  # released ONCE, not twice

    # The partial unique index only counts ACTIVE tickets: booking again works.
    assert (await rsvp(attendee_client, event)).status_code == 201
    assert await seats(event.ticket_types[0].id) == (1, 1)


async def test_cannot_cancel_after_the_start(attendee_client, make_event):
    event = await make_event(starts_in=timedelta(days=2))
    ticket = (await rsvp(attendee_client, event)).json()
    async with TestSessionLocal() as session:
        stored = await session.get(type(event), event.id)
        stored.starts_at = datetime.now(UTC) - timedelta(minutes=5)  # time passes...
        await session.commit()

    response = await attendee_client.post(f"{TICKETS}/{ticket['id']}/cancel")

    assert response.status_code == 409
    assert response.json()["code"] == "REGISTRATION_CLOSED"


async def test_my_tickets_are_private_and_split_by_time(client, attendee_client, make_event, make_organizer):
    organizer = await make_organizer()
    soon = await make_event("Soon", organizer=organizer, starts_in=timedelta(days=1))
    later = await make_event("Later", organizer=organizer, starts_in=timedelta(days=5))
    await rsvp(attendee_client, later)
    mine = (await rsvp(attendee_client, soon)).json()
    (stranger,) = await make_users(1, prefix="stranger")

    upcoming = (await attendee_client.get(TICKETS)).json()
    past = (await attendee_client.get(TICKETS, params={"when": "past"})).json()

    assert [t["event"]["title"] for t in upcoming] == ["Soon", "Later"]
    assert past == []
    assert (await client.get(f"{TICKETS}/{mine['id']}", headers=stranger)).status_code == 404
    assert (await client.get(TICKETS, headers=stranger)).json() == []


# ------------------------------------------------- the RSVP filter (Phase 4 leftover)


async def test_rsvped_filter(client, attendee_client, make_event, make_organizer):
    organizer = await make_organizer()
    going = await make_event("Going", organizer=organizer, starts_in=timedelta(days=1))
    await make_event("Not going", organizer=organizer, starts_in=timedelta(days=2))
    await rsvp(attendee_client, going)

    mine = (await attendee_client.get(EVENTS, params={"rsvped": "true"})).json()["items"]
    others = (await attendee_client.get(EVENTS, params={"rsvped": "false"})).json()["items"]

    assert [(e["title"], e["isRsvped"]) for e in mine] == [("Going", True)]
    assert [e["title"] for e in others] == ["Not going"]
    assert (await client.get(EVENTS, params={"rsvped": "true"})).status_code == 401


# ------------------------------------------------------------- check-in


@pytest.fixture
async def my_event(make_event):
    """An event of organizer_client's organizer, starting in 1 hour (check-in is open)."""
    async with TestSessionLocal() as session:
        organizer = await session.scalar(select(Organizer).where(Organizer.name == "Test Organizer"))
    return await make_event("Door test", organizer=organizer, starts_in=timedelta(hours=1))


async def test_check_in(organizer_client, attendee_client, my_event):
    ticket = (await rsvp(attendee_client, my_event)).json()

    first = await organizer_client.post("/api/v1/organizer/check-in", json={"code": ticket["code"]})
    again = await organizer_client.post("/api/v1/organizer/check-in", json={"code": ticket["code"]})

    assert first.status_code == again.status_code == 200
    assert first.json()["alreadyCheckedIn"] is False and again.json()["alreadyCheckedIn"] is True
    assert first.json()["attendeeName"] == "Alex Attendee"
    assert again.json()["checkedInAt"] == first.json()["checkedInAt"]  # the first scan's time is kept

    # A used ticket can't be cancelled any more.
    assert (await attendee_client.post(f"{TICKETS}/{ticket['id']}/cancel")).status_code == 409
    attendees = (await organizer_client.get(f"/api/v1/organizer/events/{my_event.id}/attendees")).json()
    assert [(a["attendeeEmail"], a["status"]) for a in attendees] == [("attendee@example.com", "CHECKED_IN")]


async def test_check_in_refusals(client, organizer_client, attendee_client, my_event, make_event, make_organizer):
    cancelled = (await rsvp(attendee_client, my_event)).json()
    await attendee_client.post(f"{TICKETS}/{cancelled['id']}/cancel")

    rival = await make_organizer("Rival")
    rival_event = await make_event("Rival's event", organizer=rival, starts_in=timedelta(hours=1))
    rivals_ticket = (await rsvp(attendee_client, rival_event)).json()

    async with TestSessionLocal() as session:
        organizer = await session.scalar(select(Organizer).where(Organizer.name == "Test Organizer"))
    far_event = await make_event("Next week", organizer=organizer, starts_in=timedelta(days=7))
    too_early = (await rsvp(attendee_client, far_event)).json()

    check_in = "/api/v1/organizer/check-in"
    assert (await organizer_client.post(check_in, json={"code": cancelled["code"]})).status_code == 409
    assert (await organizer_client.post(check_in, json={"code": rivals_ticket["code"]})).status_code == 404
    assert (await organizer_client.post(check_in, json={"code": too_early["code"]})).status_code == 409
    assert (await organizer_client.post(check_in, json={"code": "made-up"})).status_code == 404
    assert (await attendee_client.post(check_in, json={"code": cancelled["code"]})).status_code == 403
