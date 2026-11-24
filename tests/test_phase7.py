"""
Tests for Phase 7: settings, rate limits, and live seats (LISTEN/NOTIFY + SSE).

The SSE ENDPOINT can't be read through httpx's in-memory ASGITransport: it
waits for the WHOLE response before returning, and a live stream never ends.
So the stream GENERATOR is tested directly (the same code the endpoint
returns), and the real HTTP stream was checked against a running server
(docs/PHASE_7_SUMMARY.md).
"""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

import app.core.live_seats as live_seats
from app.core.config import settings
from app.core.live_seats import LiveSeatsHub
from app.models import Notification, NotificationKind, NotificationStatus, Organizer, TicketKind
from app.services.live_stream import seat_events
from tests.conftest import TEST_PASSWORD, TestSessionLocal, create_user, make_users

EVENTS = "/api/v1/events"
SETTINGS = "/api/v1/settings"


# -------------------------------------------------------------- settings


async def test_settings_defaults_and_update(attendee_client):
    defaults = (await attendee_client.get(SETTINGS)).json()
    assert defaults == {"notificationsEnabled": True, "reminderMinutesBefore": 60, "preferredCity": None}

    changed = await attendee_client.patch(SETTINGS, json={"preferredCity": "Oakland", "notificationsEnabled": False})
    assert changed.json() == {"notificationsEnabled": False, "reminderMinutesBefore": 60, "preferredCity": "Oakland"}

    cleared = await attendee_client.patch(SETTINGS, json={"preferredCity": None})
    assert cleared.json()["preferredCity"] is None
    assert (await attendee_client.patch(SETTINGS, json={"reminderMinutesBefore": 2})).status_code == 422
    assert (await attendee_client.patch(SETTINGS, json={"theme": "DARK"})).status_code == 422  # a phone setting


async def test_the_reminder_uses_my_lead_time_and_moves_when_i_change_it(attendee_client, make_event):
    await attendee_client.patch(SETTINGS, json={"reminderMinutesBefore": 30})
    event = await make_event(starts_in=timedelta(days=2))
    await attendee_client.post(f"{EVENTS}/{event.id}/rsvp", json={"ticketTypeId": str(event.ticket_types[0].id)})

    async def reminder_due_at():
        async with TestSessionLocal() as session:
            statement = select(Notification.due_at).where(Notification.kind == NotificationKind.EVENT_REMINDER)
            return await session.scalar(statement)

    assert await reminder_due_at() == event.starts_at - timedelta(minutes=30)
    await attendee_client.patch(SETTINGS, json={"reminderMinutesBefore": 120})
    assert await reminder_due_at() == event.starts_at - timedelta(minutes=120)  # the QUEUED one moved


async def test_notifications_off_means_skipped(attendee_client, make_event, make_worker):
    await attendee_client.patch(SETTINGS, json={"notificationsEnabled": False})
    event = await make_event()
    await attendee_client.post(f"{EVENTS}/{event.id}/rsvp", json={"ticketTypeId": str(event.ticket_types[0].id)})
    worker, provider = make_worker()

    stats = await worker.run_once()

    assert (stats.sent, stats.skipped, provider.requests) == (0, 1, 0)
    async with TestSessionLocal() as session:
        row = await session.scalar(select(Notification).where(Notification.kind == NotificationKind.RSVP_CONFIRMED))
    assert row.status == NotificationStatus.SKIPPED
    assert "turned notifications off" in row.last_error


# ------------------------------------------------------------ rate limits


async def login(client, email, password=TEST_PASSWORD):
    return await client.post("/api/v1/auth/login", data={"username": email, "password": password})


async def test_failed_logins_count_too(client):
    """
    THE TRAP from app/core/rate_limit.py: a failed login rolls back its
    transaction. If the counter were in it, wrong passwords would never count.
    """
    await create_user("victim@example.com")

    statuses = []
    for _ in range(6):
        statuses.append((await login(client, "victim@example.com", "wrong-password")).status_code)

    assert statuses == [401, 401, 401, 401, 401, 429]  # the 6th attempt in a minute is refused
    blocked = await login(client, "victim@example.com")  # even WITH the right password, for now
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "RATE_LIMITED"
    assert 1 <= int(blocked.headers["Retry-After"]) <= 61


async def test_the_email_limit_is_per_email(client):
    await create_user("a@example.com")
    await create_user("b@example.com")
    for _ in range(5):
        await login(client, "a@example.com", "wrong-password")

    assert (await login(client, "b@example.com")).status_code == 200


async def test_the_ip_limit_catches_many_accounts_from_one_address(client, monkeypatch):
    monkeypatch.setattr(settings, "login_limit_per_ip_per_minute", 3)
    statuses = []
    for number in range(4):
        statuses.append((await login(client, f"guess{number}@example.com", "x")).status_code)

    assert statuses == [401, 401, 401, 429]


async def test_concurrent_attempts_are_counted_exactly(client, monkeypatch):
    """20 logins AT ONCE against a limit of 10: exactly 10 get through (an atomic counter)."""
    monkeypatch.setattr(settings, "login_limit_per_email_per_minute", 10)
    await create_user("busy@example.com")

    responses = await asyncio.gather(*[login(client, "busy@example.com", "wrong-password") for _ in range(20)])

    statuses = [response.status_code for response in responses]
    assert (statuses.count(401), statuses.count(429)) == (10, 10)


async def test_booking_is_rate_limited_per_user(client, make_event, make_organizer, monkeypatch):
    monkeypatch.setattr(settings, "rsvp_limit_per_user_per_minute", 2)
    organizer = await make_organizer()
    events = []
    for day in range(3):
        events.append(await make_event(f"Event {day}", organizer=organizer, starts_in=timedelta(days=day + 1)))
    (headers,) = await make_users(1)

    statuses = []
    for event in events:
        response = await client.post(
            f"{EVENTS}/{event.id}/rsvp", json={"ticketTypeId": str(event.ticket_types[0].id)}, headers=headers
        )
        statuses.append(response.status_code)

    assert statuses == [201, 201, 429]


# ------------------------------------------------------------ live seats


@pytest.fixture
async def hub():
    """A real LiveSeatsHub on the TEST database: a real LISTEN connection."""
    live = LiveSeatsHub(settings.test_database_url, TestSessionLocal)
    await live.start()
    yield live
    await live.stop()


async def never_disconnected() -> bool:
    return False


async def next_data(stream) -> dict:
    """The next `data:` payload from the SSE generator (skipping retry/keep-alive lines)."""
    while True:
        chunk = await asyncio.wait_for(anext(stream), timeout=5)
        for line in chunk.splitlines():
            if line.startswith("data: "):
                return json.loads(line[len("data: "):])


async def test_a_booking_reaches_a_live_viewer(client, hub, make_event):
    event = await make_event(tickets=[(TicketKind.STANDARD, "10.00", 50, 10)])
    (headers,) = await make_users(1)
    stream = seat_events(hub, TestSessionLocal, event.id, never_disconnected, heartbeat_seconds=5)

    first = await next_data(stream)
    await client.post(f"{EVENTS}/{event.id}/rsvp", json={"ticketTypeId": str(event.ticket_types[0].id)}, headers=headers)
    second = await next_data(stream)
    await stream.aclose()

    assert (first["seatsLeft"], second["seatsLeft"]) == (40, 39)
    assert second["attendeeCount"] == 11
    assert hub.viewer_count() == 0  # closing the stream unsubscribed it


async def test_a_rolled_back_booking_announces_nothing(client, hub, make_event):
    """pg_notify inside a transaction that ROLLS BACK (sold out) is never delivered."""
    event = await make_event(tickets=[(TicketKind.STANDARD, "10.00", 1, 1)])  # full
    (headers,) = await make_users(1)
    queue = hub.subscribe(event.id)

    response = await client.post(f"{EVENTS}/{event.id}/rsvp", json={"ticketTypeId": str(event.ticket_types[0].id)}, headers=headers)
    await asyncio.sleep(0.3)  # time for a notification to arrive, if there were one

    assert response.status_code == 409
    assert queue.empty()
    assert hub.notifications_received == 0


async def test_one_query_per_change_for_many_viewers(client, hub, make_event):
    """
    50 viewers of one event, 1 booking: ONE snapshot query in the hub, and
    all 50 viewers get the new number.
    """
    event = await make_event(tickets=[(TicketKind.STANDARD, "10.00", 100, 0)])
    (headers,) = await make_users(1)
    queues = [hub.subscribe(event.id) for _ in range(50)]

    await client.post(f"{EVENTS}/{event.id}/rsvp", json={"ticketTypeId": str(event.ticket_types[0].id)}, headers=headers)
    snapshots = await asyncio.gather(*[asyncio.wait_for(queue.get(), 5) for queue in queues])

    assert {snapshot["seatsLeft"] for snapshot in snapshots} == {99}
    assert hub.snapshot_loads == 1


async def test_a_burst_of_bookings_is_coalesced(client, hub, make_event, monkeypatch):
    """
    Notifications that arrive WHILE a snapshot is loading are merged into ONE
    more load. A first version of this test assumed 20 bookings would always
    coalesce: run alone it failed 12/12 (20 loads for 20 bookings), because
    each tiny load finished before the next booking committed. Coalescing only
    happens when loads overlap notifications (as in the 1,000-viewer load
    test), so here each load is made slow on purpose.
    """
    real_load = live_seats.load_snapshot

    async def slow_load(session_factory, event_id):
        await asyncio.sleep(0.1)  # a busy database
        return await real_load(session_factory, event_id)

    monkeypatch.setattr(live_seats, "load_snapshot", slow_load)
    event = await make_event(tickets=[(TicketKind.STANDARD, "10.00", 100, 0)])
    users = await make_users(20)
    queue = hub.subscribe(event.id)

    await asyncio.gather(*[
        client.post(f"{EVENTS}/{event.id}/rsvp", json={"ticketTypeId": str(event.ticket_types[0].id)}, headers=headers)
        for headers in users
    ])
    final = None
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        try:
            final = await asyncio.wait_for(queue.get(), 0.5)
        except TimeoutError:
            break  # quiet for 0.5 s: the burst is over
        if final["seatsLeft"] == 80:
            break

    assert final["seatsLeft"] == 80  # coalescing never loses the LAST state
    assert hub.notifications_received == 20
    assert hub.snapshot_loads < 10


async def test_cancelling_the_event_closes_the_stream(organizer_client, hub, make_event):
    async with TestSessionLocal() as session:
        organizer = await session.scalar(select(Organizer).where(Organizer.name == "Test Organizer"))
    event = await make_event(organizer=organizer, starts_in=timedelta(days=4))
    stream = seat_events(hub, TestSessionLocal, event.id, never_disconnected, heartbeat_seconds=5)
    await next_data(stream)

    await organizer_client.post(f"/api/v1/organizer/events/{event.id}/cancel", json={"reason": "Storm"})
    closed = await next_data(stream)

    assert closed == {"reason": "The event is no longer available."}
    with pytest.raises(StopAsyncIteration):
        await anext(stream)  # the stream ended by itself


async def test_keep_alive_while_nothing_happens(hub, make_event):
    event = await make_event()
    stream = seat_events(hub, TestSessionLocal, event.id, never_disconnected, heartbeat_seconds=0.2)
    await next_data(stream)  # retry line + the first snapshot

    chunk = await asyncio.wait_for(anext(stream), timeout=2)
    await stream.aclose()

    assert chunk == ": keep-alive\n\n"


async def test_the_live_endpoint_without_a_hub_is_503(client, make_event):
    """In the in-memory tests the lifespan never runs, so no hub exists."""
    event = await make_event()

    response = await client.get(f"{EVENTS}/{event.id}/live")

    assert response.status_code == 503
    assert response.json()["code"] == "LIVE_UNAVAILABLE"
