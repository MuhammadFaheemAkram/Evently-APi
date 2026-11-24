"""
LIVE SEATS LOAD TEST (Phase 7): many phones watching one event while seats sell.

1. Start the server (ONE process, so /lab/live-stats sees the whole picture):
       uvicorn app.main:app --port 8002
2. Run:
       python -m scripts.live_seats_load_test                       # 500 viewers, 50 bookings
       python -m scripts.live_seats_load_test --viewers 1000 --bookings 200

It creates a temporary event and users, opens the live streams GRADUALLY
(macOS refuses more than 128 brand-new connections waiting at once, see
Phase 5), books seats concurrently, and reports:
  - how long until the LAST viewer saw the final number
  - how many updates a viewer received (fewer than bookings = coalescing)
  - the hub's counters: NOTIFYs received vs snapshot queries run
  - database connections in use while all streams were open
Everything it created is deleted at the end.
"""

import argparse
import asyncio
import json
import statistics
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import delete, select, text

from app.core.database import SessionLocal, engine
from app.core.security import create_access_token
from app.models import (
    Event,
    EventCategory,
    EventStatus,
    LocationType,
    Notification,
    Organizer,
    RateLimitCounter,
    Ticket,
    TicketKind,
    TicketType,
    User,
)

BASE_URL = "http://127.0.0.1:8002"
EMAIL_DOMAIN = "@live.invalid"


async def create_fixture(users: int, capacity: int) -> tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    async with SessionLocal() as db:
        organizer = (await db.scalars(select(Organizer).order_by(Organizer.name))).first()
        starts_at = datetime.now(UTC) + timedelta(days=30)
        event = Event(
            organizer_id=organizer.id,
            organizer_name=organizer.name,
            title="Live seats load test",
            category=EventCategory.MUSIC,
            status=EventStatus.PUBLISHED,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=2),
            location_type=LocationType.ONLINE,
            meeting_url="https://example.com/live",
            published_at=datetime.now(UTC),
            ticket_types=[TicketType(kind=TicketKind.STANDARD, price=Decimal("10.00"), capacity=capacity, sold=0)],
            sessions=[],
        )
        db.add(event)
        rows = [User(email=f"live{n}{EMAIL_DOMAIN}", full_name=f"Live {n}", hashed_password="!") for n in range(users)]
        db.add_all(rows)
        await db.commit()
        return event.id, event.ticket_types[0].id, [user.id for user in rows]


async def clean_up(event_id: uuid.UUID) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(Notification).where(Notification.event_id == event_id))
        await db.execute(delete(Ticket).where(Ticket.event_id == event_id))
        await db.execute(delete(Event).where(Event.id == event_id))
        await db.execute(delete(RateLimitCounter).where(RateLimitCounter.key.like("rsvp:user:%")))
        await db.execute(delete(User).where(User.email.like(f"%{EMAIL_DOMAIN}")))
        await db.commit()


async def hub_stats() -> dict:
    """
    A FRESH client for each control request. Found the hard way: a request sent
    on a pooled connection that had been idle longer than Uvicorn's keep-alive
    timeout (5 s) failed with ReadError: the server closed the connection just
    as we reused it. Most likely the cause of Phase 5's one-off error too.
    """
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as client:
        return (await client.get("/lab/live-stats")).json()


async def app_connections() -> int:
    async with SessionLocal() as db:
        statement = text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
        return await db.scalar(statement)


class Viewer:
    def __init__(self):
        self.seats_seen: list[int] = []
        self.times: list[float] = []
        self.ready = asyncio.Event()

    async def watch(self, client: httpx.AsyncClient, event_id: uuid.UUID, target: int, done: asyncio.Event) -> None:
        async with client.stream("GET", f"/api/v1/events/{event_id}/live") as response:
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                seats = json.loads(line[6:])["seatsLeft"]
                self.seats_seen.append(seats)
                self.times.append(time.perf_counter())
                self.ready.set()
                if seats == target or done.is_set():
                    return


async def main(viewers: int, bookings: int) -> None:
    capacity = bookings * 2
    event_id, ticket_type_id, user_ids = await create_fixture(bookings, capacity)
    target = capacity - bookings
    tasks = []
    try:
        limits = httpx.Limits(max_connections=None, max_keepalive_connections=None)
        async with httpx.AsyncClient(base_url=BASE_URL, limits=limits, timeout=120) as client:
            idle_connections = await app_connections()
            done = asyncio.Event()
            watchers = [Viewer() for _ in range(viewers)]
            for number, viewer in enumerate(watchers):
                tasks.append(asyncio.create_task(viewer.watch(client, event_id, target, done)))
                if number % 50 == 49:
                    await asyncio.sleep(0.2)  # open gradually: the OS accept queue is 128 on macOS
            await asyncio.wait_for(asyncio.gather(*(viewer.ready.wait() for viewer in watchers)), 60)
            streaming_connections = await app_connections()
            stats_before = await hub_stats()

            async def book(user_id):
                headers = {"Authorization": f"Bearer {create_access_token(user_id)}"}
                return await client.post(
                    f"/api/v1/events/{event_id}/rsvp", json={"ticketTypeId": str(ticket_type_id)}, headers=headers
                )

            started = time.perf_counter()
            responses = await asyncio.gather(*(book(user_id) for user_id in user_ids))
            last_booking_done = time.perf_counter()
            await asyncio.wait_for(asyncio.gather(*tasks), 60)
            everyone_updated = max(viewer.times[-1] for viewer in watchers)
            stats_after = await hub_stats()
            done.set()

        created = sum(1 for response in responses if response.status_code == 201)
        updates = [len(viewer.seats_seen) - 1 for viewer in watchers]  # minus the initial snapshot
        print(f"{viewers} live viewers, {bookings} bookings at once ({created} created)\n")
        print(f"  bookings took                     {(last_booking_done - started) * 1000:7.0f} ms")
        print(f"  last viewer saw the final number  {(everyone_updated - last_booking_done) * 1000:7.0f} ms after the last booking returned")
        print(f"  updates per viewer                {statistics.mean(updates):7.1f} (for {bookings} bookings: coalescing)")
        print(f"  every viewer ended on             seatsLeft = {target}: {all(v.seats_seen[-1] == target for v in watchers)}")
        print(f"  NOTIFYs received by the hub       {stats_after['notificationsReceived'] - stats_before['notificationsReceived']:7}")
        print(f"  snapshot queries run by the hub   {stats_after['snapshotLoads'] - stats_before['snapshotLoads']:7}  (one per change, not per viewer)")
        print(f"  DB connections: before {idle_connections}, with {viewers} streams open {streaming_connections}")
    finally:
        for task in tasks:
            task.cancel()
        await clean_up(event_id)
        print("\nCleaned up.")
    await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Live seats (SSE) load test.")
    parser.add_argument("--viewers", type=int, default=500)
    parser.add_argument("--bookings", type=int, default=50)
    arguments = parser.parse_args()
    asyncio.run(main(arguments.viewers, arguments.bookings))
