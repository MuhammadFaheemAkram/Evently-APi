"""
Tests for the outbox and the notification worker (Phase 6).

Every test gets a FRESH fake push provider (app/fakes/push_provider.py),
reached in memory through httpx's ASGITransport: no port, no network. Its
counters show what really arrived: `requests` (every call, including
failures and repeats), `delivered` (unique messages), `max_in_flight`.
"""

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport
from sqlalchemy import func, select, update

from app.core.push import PushClient, create_push_http_client
from app.fakes.push_provider import create_push_provider
from app.models import Event, Notification, NotificationKind, NotificationStatus, Organizer, TicketKind, User
from app.repositories import NotificationRepository
from app.services.notification_worker import NotificationWorker, WorkerSettings, render
from tests.conftest import TestSessionLocal, make_users, test_password_hash

EVENTS = "/api/v1/events"


@pytest.fixture
async def make_worker():
    """
    Factory: make_worker(latency=0.0, failure_rate=0.0, provider=None, **worker_settings)
    -> (worker, provider_state). Pass `provider=` to let several workers share
    ONE provider. Every HTTP client is closed after the test.
    """
    clients = []

    def _make_worker(latency: float = 0.0, failure_rate: float = 0.0, provider=None, **overrides):
        if provider is None:
            provider = create_push_provider(latency_seconds=latency, failure_rate=failure_rate, seed=7)
        http = create_push_http_client("http://push.test", 5.0, transport=ASGITransport(app=provider))
        clients.append(http)
        worker_settings = WorkerSettings(retry_base_seconds=0.01, poll_seconds=0.05)
        for name, value in overrides.items():
            setattr(worker_settings, name, value)
        return NotificationWorker(TestSessionLocal, PushClient(http), worker_settings), provider.state.push

    yield _make_worker
    for client in clients:
        await client.aclose()


async def notifications(**filters) -> list[Notification]:
    async with TestSessionLocal() as session:
        statement = select(Notification).order_by(Notification.due_at)
        for name, value in filters.items():
            statement = statement.where(getattr(Notification, name) == value)
        return list((await session.scalars(statement)).all())


async def queue_cancellations(event: Event, count: int) -> None:
    """Queue `count` EVENT_CANCELLED notifications (for `count` new users), due now."""
    password_hash = await test_password_hash()
    async with TestSessionLocal() as session:
        users = []
        for number in range(count):
            users.append(User(email=f"holder{number}@example.com", full_name=f"Holder {number}", hashed_password=password_hash))
        session.add_all(users)
        await session.flush()
        repository = NotificationRepository(session)
        for user in users:
            await repository.enqueue(
                user.id, NotificationKind.EVENT_CANCELLED, event.id, None, f"cancelled:{event.id}:{user.id}", datetime.now(UTC)
            )
        await session.commit()


async def rsvp(client, event):
    response = await client.post(f"{EVENTS}/{event.id}/rsvp", json={"ticketTypeId": str(event.ticket_types[0].id)})
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------- the outbox


async def test_booking_queues_a_confirmation_and_a_reminder(attendee_client, make_event):
    event = await make_event(starts_in=timedelta(days=2))

    ticket = await rsvp(attendee_client, event)

    rows = await notifications()
    assert [(row.kind, row.status) for row in rows] == [
        (NotificationKind.RSVP_CONFIRMED, NotificationStatus.PENDING),
        (NotificationKind.EVENT_REMINDER, NotificationStatus.PENDING),
    ]
    assert rows[1].due_at == event.starts_at - timedelta(minutes=60)
    assert rows[0].ticket_id == rows[1].ticket_id == uuid.UUID(ticket["id"])


async def test_a_failed_booking_queues_nothing(attendee_client, make_event):
    """The outbox rows are in the booking's transaction: SOLD_OUT rolls them back too."""
    event = await make_event(tickets=[(TicketKind.STANDARD, "10.00", 1, 1)])

    response = await attendee_client.post(f"{EVENTS}/{event.id}/rsvp", json={"ticketTypeId": str(event.ticket_types[0].id)})

    assert response.status_code == 409
    assert await notifications() == []


async def test_no_reminder_when_booking_right_before_the_start(attendee_client, make_event):
    event = await make_event(starts_in=timedelta(minutes=30))

    await rsvp(attendee_client, event)

    assert [row.kind for row in await notifications()] == [NotificationKind.RSVP_CONFIRMED]


async def test_cancelling_an_event_queues_one_message_per_ticket_holder(organizer_client, make_event, client):
    async with TestSessionLocal() as session:
        organizer = await session.scalar(select(Organizer).where(Organizer.name == "Test Organizer"))
    event = await make_event(organizer=organizer, starts_in=timedelta(days=3))
    holders = await make_users(3)
    for headers in holders:
        await client.post(f"{EVENTS}/{event.id}/rsvp", json={"ticketTypeId": str(event.ticket_types[0].id)}, headers=headers)

    response = await organizer_client.post(f"/api/v1/organizer/events/{event.id}/cancel", json={"reason": "Storm warning"})

    assert response.status_code == 200
    cancelled = await notifications(kind=NotificationKind.EVENT_CANCELLED)
    assert len(cancelled) == 3
    assert len({row.user_id for row in cancelled}) == 3


# ------------------------------------------------------------ sending


async def test_worker_sends_what_is_due_and_keeps_the_text(attendee_client, make_event, make_worker):
    event = await make_event(starts_in=timedelta(days=2))
    await rsvp(attendee_client, event)
    worker, provider = make_worker()

    stats = await worker.run_once()

    assert (stats.claimed, stats.sent) == (1, 1)  # the confirmation; the reminder isn't due yet
    assert len(provider.delivered) == 1
    confirmed = (await notifications(kind=NotificationKind.RSVP_CONFIRMED))[0]
    assert confirmed.status == NotificationStatus.SENT
    assert confirmed.title == "You're going to Android Builders Connect"
    inbox = (await attendee_client.get("/api/v1/me/notifications")).json()
    assert [n["title"] for n in inbox] == ["You're going to Android Builders Connect"]


async def test_a_reminder_for_a_cancelled_ticket_is_skipped(attendee_client, make_event, make_worker):
    event = await make_event(starts_in=timedelta(days=2))
    ticket = await rsvp(attendee_client, event)
    await attendee_client.post(f"/api/v1/me/tickets/{ticket['id']}/cancel")
    async with TestSessionLocal() as session:  # pretend the reminder time has come
        await session.execute(update(Notification).values(due_at=datetime.now(UTC) - timedelta(seconds=1)))
        await session.commit()
    worker, provider = make_worker()

    stats = await worker.run_once()

    assert (stats.sent, stats.skipped) == (0, 2)  # both checked against TODAY's data
    assert provider.requests == 0
    assert {row.status for row in await notifications()} == {NotificationStatus.SKIPPED}


async def test_times_are_shown_in_the_users_time_zone(make_event):
    event = await make_event()
    event.starts_at = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)
    user = User(email="x@example.com", full_name="X", hashed_password="!", time_zone="Asia/Karachi")
    notification = Notification(kind=NotificationKind.EVENT_CANCELLED, event_id=event.id, user_id=uuid.uuid4())

    title, body = render(notification, event, None, user, datetime.now(UTC))

    assert "Thu 03 Dec, 23:00" in body  # 18:00 UTC = 23:00 in Karachi


# ------------------------------------------------------ retries and failure


async def test_a_failed_push_is_retried_later_then_given_up(make_event, make_worker):
    event = await make_event()
    await queue_cancellations(event, 1)
    worker, provider = make_worker(failure_rate=1.0, max_attempts=2)

    first = await worker.run_once()
    row = (await notifications())[0]
    assert (first.retried, row.status, row.attempts) == (1, NotificationStatus.PENDING, 1)
    assert row.due_at > datetime.now(UTC) - timedelta(seconds=1)  # pushed back by the backoff
    assert "503" in row.last_error

    await asyncio.sleep(0.1)  # let the (tiny, test-sized) backoff pass
    second = await worker.run_once()
    row = (await notifications())[0]
    assert (second.failed, row.status, row.attempts) == (1, NotificationStatus.FAILED, 2)
    assert provider.requests == 2


async def test_a_flaky_provider_still_gets_everything_exactly_once(make_event, make_worker):
    """30% of requests fail. Keep running: every message arrives, none twice."""
    event = await make_event()
    await queue_cancellations(event, 40)
    worker, provider = make_worker(failure_rate=0.3, max_attempts=20)

    for _ in range(50):
        await worker.run_once()
        if not await notifications(status=NotificationStatus.PENDING):
            break
        await asyncio.sleep(0.05)

    assert {row.status for row in await notifications()} == {NotificationStatus.SENT}
    assert len(provider.delivered) == 40
    assert provider.requests > 40  # the failures were retried
    assert provider.duplicates == 0


# ------------------------------------------------------------ fan-out


async def test_fan_out_sends_concurrently_up_to_the_limit(make_event, make_worker):
    """40 pushes of 0.1 s each: ~4 s one by one, ~0.2 s with 20 in flight."""
    event = await make_event()
    await queue_cancellations(event, 40)
    worker, provider = make_worker(latency=0.1, concurrency=20)

    started = time.perf_counter()
    stats = await worker.run_once()
    took = time.perf_counter() - started

    assert stats.sent == 40
    assert provider.max_in_flight == 20  # never more than the Semaphore allows
    assert took < 1.0


async def test_concurrency_1_sends_one_at_a_time(make_event, make_worker):
    event = await make_event()
    await queue_cancellations(event, 5)
    worker, provider = make_worker(latency=0.1, concurrency=1)

    started = time.perf_counter()
    await worker.run_once()

    assert provider.max_in_flight == 1
    assert time.perf_counter() - started >= 0.5


# --------------------------------------------------- several workers, crashes


async def test_two_workers_never_send_the_same_message(make_event, make_worker):
    """
    Two workers claim from the same outbox at the same moment. FOR UPDATE
    SKIP LOCKED gives them DIFFERENT rows: 60 messages, 60 requests, no repeats.
    """
    event = await make_event()
    await queue_cancellations(event, 60)
    provider_app = create_push_provider(latency_seconds=0.02)
    first, state = make_worker(provider=provider_app, batch_size=10)
    second, _ = make_worker(provider=provider_app, batch_size=10)

    for _ in range(10):
        await asyncio.gather(first.run_once(), second.run_once())

    assert len(state.delivered) == 60
    assert state.requests == 60  # each message sent ONCE, not once per worker
    assert {row.attempts for row in await notifications()} == {1}


async def test_a_crashed_workers_messages_come_back_after_the_lease(make_event, make_worker):
    """
    A worker claims 3 messages and dies before sending (we claim and stop).
    While the lease is valid, nobody else may take them; once it expires,
    the next worker does.
    """
    event = await make_event()
    await queue_cancellations(event, 3)
    async with TestSessionLocal() as session:
        claimed = await NotificationRepository(session).claim_due(50, timedelta(seconds=60))
        await session.commit()
    assert len(claimed) == 3
    worker, provider = make_worker()

    assert (await worker.run_once()).claimed == 0  # still leased to the "dead" worker

    async with TestSessionLocal() as session:  # ... a minute passes
        await session.execute(update(Notification).values(locked_until=datetime.now(UTC) - timedelta(seconds=1)))
        await session.commit()
    stats = await worker.run_once()

    assert stats.sent == 3
    assert {row.attempts for row in await notifications()} == {2}


# ---------------------------------------------------- graceful shutdown


async def test_graceful_stop_finishes_the_batch(make_event, make_worker):
    """stop.set() while pushes are in flight: the batch is still sent AND recorded."""
    event = await make_event()
    await queue_cancellations(event, 10)
    worker, provider = make_worker(latency=0.3)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_forever(stop))

    while provider.in_flight == 0:  # wait until pushes are on their way
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=5)

    assert {row.status for row in await notifications()} == {NotificationStatus.SENT}
    assert len(provider.delivered) == 10


async def test_cancelling_instead_leaves_rows_for_the_lease(make_event, make_worker):
    """The contrast: task.cancel() mid-send leaves the batch in SENDING (until the lease expires)."""
    event = await make_event()
    await queue_cancellations(event, 10)
    worker, provider = make_worker(latency=0.3)
    task = asyncio.create_task(worker.run_forever(asyncio.Event()))

    while provider.in_flight == 0:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert {row.status for row in await notifications()} == {NotificationStatus.SENDING}
    async with TestSessionLocal() as session:
        pending = await session.scalar(select(func.count(Notification.id)).where(Notification.locked_until > func.now()))
    assert pending == 10  # they'll come back when the lease runs out
