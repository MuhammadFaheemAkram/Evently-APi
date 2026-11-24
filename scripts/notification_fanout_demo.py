"""
MEASURE THE FAN-OUT (Phase 6): the same notifications sent with different
concurrency limits, through the real worker code.

    python -m scripts.notification_fanout_demo                     # 100 messages, 0.1 s each
    python -m scripts.notification_fanout_demo --messages 200 --latency 0.2
    python -m scripts.notification_fanout_demo --failure-rate 0.3  # with retries

The fake push provider runs IN THIS PROCESS (httpx ASGITransport: real HTTP
requests and responses, no network), with the latency you choose. For each
concurrency level the script queues N "event cancelled" notifications in the
dev database, runs the worker until they're all done, and prints the time.
Everything it creates is deleted at the end.
"""

import argparse
import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta

from httpx import ASGITransport
from sqlalchemy import delete, func, select

from app.core.database import SessionLocal, engine
from app.core.push import PushClient, create_push_http_client
from app.fakes.push_provider import create_push_provider
from app.models import (
    Event,
    EventCategory,
    EventStatus,
    LocationType,
    Notification,
    NotificationKind,
    NotificationStatus,
    Organizer,
    User,
)
from app.repositories import NotificationRepository
from app.services.notification_worker import NotificationWorker, WorkerSettings

EMAIL_DOMAIN = "@fanout.invalid"


async def create_fixture(messages: int) -> uuid.UUID:
    async with SessionLocal() as db:
        organizer = (await db.scalars(select(Organizer).order_by(Organizer.name))).first()
        if organizer is None:
            raise SystemExit("No organizers: run `python -m scripts.seed_demo_data` first.")
        starts_at = datetime.now(UTC) + timedelta(days=30)
        event = Event(
            organizer_id=organizer.id,
            organizer_name=organizer.name,
            title="Fan-out demo",
            category=EventCategory.MUSIC,
            status=EventStatus.CANCELLED,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=2),
            location_type=LocationType.ONLINE,
            published_at=datetime.now(UTC),
            cancelled_at=datetime.now(UTC),
            cancellation_reason="Demo",
            ticket_types=[],
            sessions=[],
        )
        db.add(event)
        users = []
        for number in range(messages):
            users.append(User(email=f"fan{number}{EMAIL_DOMAIN}", full_name=f"Fan {number}", hashed_password="!unusable"))
        db.add_all(users)
        await db.commit()
        return event.id


async def queue(event_id: uuid.UUID, round_label: str) -> None:
    async with SessionLocal() as db:
        users = (await db.scalars(select(User).where(User.email.like(f"%{EMAIL_DOMAIN}")))).all()
        repository = NotificationRepository(db)
        for user in users:
            await repository.enqueue(
                user.id, NotificationKind.EVENT_CANCELLED, event_id, None,
                f"fanout:{round_label}:{user.id}", datetime.now(UTC),
            )
        await db.commit()


async def unfinished(event_id: uuid.UUID) -> int:
    """Messages not yet SENT / SKIPPED / FAILED (pending, or waiting for a retry)."""
    async with SessionLocal() as db:
        statement = select(func.count(Notification.id)).where(
            Notification.event_id == event_id,
            Notification.status.in_((NotificationStatus.PENDING, NotificationStatus.SENDING)),
        )
        return await db.scalar(statement)


async def clean_up(event_id: uuid.UUID) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(Notification).where(Notification.event_id == event_id))
        await db.execute(delete(Event).where(Event.id == event_id))
        await db.execute(delete(User).where(User.email.like(f"%{EMAIL_DOMAIN}")))
        await db.commit()


async def measure(event_id, messages, concurrency, latency, failure_rate) -> None:
    await queue(event_id, f"c{concurrency}")
    provider = create_push_provider(latency_seconds=latency, failure_rate=failure_rate, seed=1)
    async with create_push_http_client("http://push.local", 10, transport=ASGITransport(app=provider)) as http:
        settings = WorkerSettings(batch_size=messages, concurrency=concurrency, max_attempts=20, retry_base_seconds=0.05)
        worker = NotificationWorker(SessionLocal, PushClient(http), settings)
        started = time.perf_counter()
        runs = 0
        while await unfinished(event_id) > 0:
            # Stop only when NOTHING is left. (A first version stopped when a
            # run claimed nothing, but failed messages may still be waiting
            # out their backoff: not due yet, yet not done. 95 of 100 arrived.)
            stats = await worker.run_once()
            runs += 1
            if stats.claimed == 0:
                await asyncio.sleep(0.05)  # the rest are waiting for their retry time
        took = time.perf_counter() - started
    state = provider.state.push
    print(
        f"  concurrency {concurrency:>3}: {took:6.2f} s   delivered {len(state.delivered):>4}   "
        f"requests {state.requests:>4}   max in flight {state.max_in_flight:>3}   worker runs {runs}"
    )
    async with SessionLocal() as db:  # this round's rows are done; next round queues new ones
        await db.execute(delete(Notification).where(Notification.event_id == event_id))
        await db.commit()


async def main(messages: int, latency: float, failure_rate: float, levels: list[int]) -> None:
    event_id = await create_fixture(messages)
    try:
        print(f"{messages} messages, {latency} s each, failure rate {failure_rate:.0%}\n")
        for concurrency in levels:
            await measure(event_id, messages, concurrency, latency, failure_rate)
    finally:
        await clean_up(event_id)
        print("\nCleaned up.")
    await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Measure the notification worker's fan-out.")
    parser.add_argument("--messages", type=int, default=100)
    parser.add_argument("--latency", type=float, default=0.1)
    parser.add_argument("--failure-rate", type=float, default=0.0)
    parser.add_argument("--levels", type=int, nargs="+", default=[1, 5, 20, 50, 100])
    arguments = parser.parse_args()
    asyncio.run(main(arguments.messages, arguments.latency, arguments.failure_rate, arguments.levels))
