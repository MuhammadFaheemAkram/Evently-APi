"""
THREE WAYS TO TAKE A SEAT, raced against each other (Phase 5).

20 people try to take one of 5 seats at the same moment, each on their own
database connection (like 20 real requests). The question is always:
afterwards, does the number of people who "got a seat" equal the `sold`
counter, and is it at most 5?

    1. NAIVE: read `sold` in Python, check it, write `sold + 1` back
    2. LOCK:  the same, but SELECT ... FOR UPDATE first (pessimistic locking)
    3. ATOMIC: one UPDATE ... WHERE sold < capacity (what the app uses)

Only the seat-taking step is tested here (no tickets): it's the part that races.
"""

import asyncio

import pytest
from sqlalchemy import select, update

from app.models import TicketKind, TicketType
from app.repositories import TicketRepository
from tests.conftest import TestSessionLocal

PEOPLE = 20
SEATS = 5


async def naive(ticket_type_id) -> bool:
    async with TestSessionLocal() as session:
        ticket_type = await session.get(TicketType, ticket_type_id)
        if ticket_type.sold >= ticket_type.capacity:
            return False
        await asyncio.sleep(0.05)  # a little work between reading and writing (a real request has some)
        await session.execute(
            update(TicketType).where(TicketType.id == ticket_type_id).values(sold=ticket_type.sold + 1)
        )
        await session.commit()
        return True


async def with_lock(ticket_type_id) -> bool:
    async with TestSessionLocal() as session:
        statement = select(TicketType).where(TicketType.id == ticket_type_id).with_for_update()
        ticket_type = (await session.scalars(statement)).one()  # the next person WAITS here
        if ticket_type.sold >= ticket_type.capacity:
            return False
        await asyncio.sleep(0.05)
        ticket_type.sold = ticket_type.sold + 1
        await session.commit()  # releases the lock
        return True


async def atomic(ticket_type_id) -> bool:
    async with TestSessionLocal() as session:
        claimed = await TicketRepository(session).claim_seat(ticket_type_id)
        await session.commit()
        return claimed


async def race(strategy, ticket_type_id) -> tuple[int, int]:
    """Run PEOPLE attempts at once; return (how many 'got a seat', final sold counter)."""
    attempts = []
    for _ in range(PEOPLE):
        attempts.append(strategy(ticket_type_id))
    results = await asyncio.gather(*attempts)
    async with TestSessionLocal() as session:
        sold = await session.scalar(select(TicketType.sold).where(TicketType.id == ticket_type_id))
    return results.count(True), sold


@pytest.fixture
async def ticket_type_id(make_event):
    event = await make_event(tickets=[(TicketKind.STANDARD, "10.00", SEATS, 0)])
    return event.ticket_types[0].id


async def test_naive_read_then_write_loses_updates(ticket_type_id):
    """
    Everyone reads sold = 0, everyone writes sold = 1. 20 people were told
    "you got a seat"; the counter says 1. A LOST UPDATE, and 15 people more
    than there are seats. Note that CHECK (sold <= capacity) can't catch it:
    the counter itself never goes above 5. The counter is just wrong.
    """
    got_a_seat, sold = await race(naive, ticket_type_id)

    assert got_a_seat > SEATS  # oversold
    assert sold < got_a_seat  # and the counter doesn't even know


async def test_row_lock_is_correct(ticket_type_id):
    got_a_seat, sold = await race(with_lock, ticket_type_id)

    assert got_a_seat == sold == SEATS


async def test_atomic_update_is_correct(ticket_type_id):
    got_a_seat, sold = await race(atomic, ticket_type_id)

    assert got_a_seat == sold == SEATS
