"""
BOOKING LOAD TEST: many users book the same event at the same moment, over
real HTTP, against a RUNNING server. (Phase 5.)

1. Start the server:   uvicorn app.main:app --port 8002
2. Run:                python -m scripts.booking_load_test
                       python -m scripts.booking_load_test --users 1000 --seats 100

What it does:
  - creates N temporary users (loadtest-N@example.invalid) and ONE published
    event with a single STANDARD ticket type of S seats, directly in the
    database
  - signs each user's access token itself (no 1,000 password hashes)
  - fires N bookings at once, each with its own Idempotency-Key, over at
    most --connections HTTP connections (default 100, reused)
  - prints the status counts, the time, the latency percentiles, and what
    the DATABASE says (sold counter vs real tickets)
  - deletes everything it created, even if something failed

WHY --connections (found while building this): with 1,000 separate
connections at once, macOS refused most of them ("All connection attempts
failed"). kern.ipc.somaxconn = 128 caps the kernel's queue of connections
waiting to be accepted. Linux servers usually allow 4,096. In production a
load balancer keeps a pool of connections to each server, which is what
the client pool imitates. --connections 0 = one connection per request, to
see the limit yourself.

WHY --processes (found while building this, Phase 1's lesson again): one
Python client process tops out around 300-400 requests/s, because httpx's
own work is Python code on one event loop. ApacheBench (`ab`, written in C)
got 2,375/s from /health where the httpx client got 378/s, so the CLIENT
was the bottleneck. The bookings are now split over several client
processes, each with its own event loop.
"""

import argparse
import asyncio
import statistics
from concurrent.futures import ProcessPoolExecutor
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import delete, func, select

from app.core.database import SessionLocal, engine
from app.core.security import create_access_token
from app.models import (
    Event,
    EventCategory,
    EventStatus,
    IdempotencyKey,
    LocationType,
    Organizer,
    Ticket,
    TicketKind,
    TicketType,
    User,
)

BASE_URL = "http://127.0.0.1:8002/api/v1"
EMAIL_DOMAIN = "@example.invalid"  # a reserved domain: can never be a real person


async def create_fixture(users: int, seats: int) -> tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    async with SessionLocal() as db:
        organizer = (await db.scalars(select(Organizer).order_by(Organizer.name))).first()
        if organizer is None:
            raise SystemExit("No organizers: run `python -m scripts.seed_demo_data` first.")
        starts_at = datetime.now(UTC) + timedelta(days=30)
        event = Event(
            organizer_id=organizer.id,
            organizer_name=organizer.name,
            title="Load test: hot event",
            description="Temporary event created by scripts/booking_load_test.py",
            category=EventCategory.MUSIC,
            status=EventStatus.PUBLISHED,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=2),
            location_type=LocationType.ONLINE,
            meeting_url="https://example.com/live/load-test",
            published_at=datetime.now(UTC),
            ticket_types=[TicketType(kind=TicketKind.STANDARD, price=Decimal("10.00"), capacity=seats, sold=0)],
            sessions=[],
        )
        db.add(event)
        user_rows = []
        for number in range(users):
            user_rows.append(
                User(email=f"loadtest-{number}{EMAIL_DOMAIN}", full_name=f"Load {number}", hashed_password="!unusable")
            )
        db.add_all(user_rows)
        await db.commit()
        user_ids = []
        for user in user_rows:
            user_ids.append(user.id)
        return event.id, event.ticket_types[0].id, user_ids


async def clean_up(event_id: uuid.UUID) -> None:
    async with SessionLocal() as db:
        load_users = select(User.id).where(User.email.like(f"%{EMAIL_DOMAIN}"))
        await db.execute(delete(Ticket).where(Ticket.event_id == event_id))
        await db.execute(delete(IdempotencyKey).where(IdempotencyKey.user_id.in_(load_users)))
        await db.execute(delete(Event).where(Event.id == event_id))  # ticket types go with it (CASCADE)
        await db.execute(delete(User).where(User.email.like(f"%{EMAIL_DOMAIN}")))
        await db.commit()


async def book(client: httpx.AsyncClient, event_id, ticket_type_id, user_id) -> tuple[int, str, float]:
    headers = {
        "Authorization": f"Bearer {create_access_token(user_id)}",
        "Idempotency-Key": str(uuid.uuid4()),
    }
    started = time.perf_counter()
    try:
        response = await client.post(
            f"/events/{event_id}/rsvp", json={"ticketTypeId": str(ticket_type_id)}, headers=headers
        )
    except httpx.HTTPError as error:
        # Counted (by error type), not raised: one failure must not abort the
        # whole burst. (A raised error inside asyncio.gather does NOT stop the
        # other requests, and the clean-up below would then delete users whose
        # requests are still in flight: exactly what the first version did.)
        return 0, type(error).__name__, time.perf_counter() - started
    took = time.perf_counter() - started
    code = response.json().get("code", "") if response.status_code != 201 else ""
    return response.status_code, code, took


async def run_chunk_async(event_id, ticket_type_id, user_ids, connections) -> list[tuple[int, str, float]]:
    limits = httpx.Limits(max_connections=connections or None)
    async with httpx.AsyncClient(base_url=BASE_URL, limits=limits, timeout=120) as client:
        attempts = []
        for user_id in user_ids:
            attempts.append(book(client, event_id, ticket_type_id, user_id))
        return await asyncio.gather(*attempts)


def run_chunk(event_id, ticket_type_id, user_ids, connections) -> list[tuple[int, str, float]]:
    """Runs in a SEPARATE PROCESS: its own Python, its own event loop, its own CPU core."""
    return asyncio.run(run_chunk_async(event_id, ticket_type_id, user_ids, connections))


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


async def main(users: int, seats: int, connections: int, processes: int) -> None:
    event_id, ticket_type_id, user_ids = await create_fixture(users, seats)
    try:
        # Deal the users out over the client processes (round-robin).
        chunks = []
        for number in range(processes):
            chunks.append(user_ids[number::processes])
        per_process = connections // processes if connections else 0

        loop = asyncio.get_running_loop()
        started = time.perf_counter()
        with ProcessPoolExecutor(max_workers=processes) as pool:
            futures = []
            for chunk in chunks:
                futures.append(loop.run_in_executor(pool, run_chunk, event_id, ticket_type_id, chunk, per_process))
            chunk_results = await asyncio.gather(*futures)
        total = time.perf_counter() - started
        results = []
        for chunk_result in chunk_results:
            results.extend(chunk_result)

        outcomes = Counter()
        latencies = []
        for status_code, code, took in results:
            outcomes[f"{status_code} {code}".strip()] += 1
            latencies.append(took)

        async with SessionLocal() as db:
            sold = await db.scalar(select(TicketType.sold).where(TicketType.id == ticket_type_id))
            tickets = await db.scalar(select(func.count(Ticket.id)).where(Ticket.event_id == event_id))

        pool = f"{connections} connections" if connections else "one connection each"
        print(f"{users} users, {seats} seats, all at once over HTTP ({pool}, {processes} client processes)\n")
        for outcome, count in sorted(outcomes.items()):
            print(f"  {outcome:<14} {count:>5}")
        print(f"\n  total time     {total:.2f} s   ({users / total:.0f} bookings/s handled)")
        print(
            f"  latency        p50 {statistics.median(latencies) * 1000:.0f} ms · "
            f"p95 {percentile(latencies, 0.95) * 1000:.0f} ms · max {max(latencies) * 1000:.0f} ms"
        )
        print(f"\n  database       sold = {sold}, tickets = {tickets}, capacity = {seats}")
        verdict = "OK" if sold == tickets <= seats else "WRONG"
        print(f"  {verdict}: every sold seat has exactly one ticket, and none beyond capacity")
    finally:
        await clean_up(event_id)
        print("\nCleaned up the temporary users, event and tickets.")
    await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Concurrent booking load test.")
    parser.add_argument("--users", type=int, default=500)
    parser.add_argument("--seats", type=int, default=50)
    parser.add_argument("--connections", type=int, default=100, help="0 = one connection per request")
    parser.add_argument("--processes", type=int, default=4, help="client processes (one event loop each)")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.users, arguments.seats, arguments.connections, arguments.processes))
