"""
OrganizerEventRepository (Phase 3): queries for ONE organizer's own events.

OWNERSHIP IS IN EVERY QUERY (as SpendWise did with user_id): every method
takes `organizer_id`, and there's no "get any event by id" here. Another
organizer's event id gives None, so the service answers 404, exactly like an
unknown id, without revealing that the event exists.

Ticket types and sessions are always loaded WITH their event (selectinload),
so the service finds a child in `event.ticket_types` without another query,
and ownership of the child comes for free: it hangs off MY event.
"""

import uuid

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Event, EventStatus


class OrganizerEventRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _owned(self, organizer_id: uuid.UUID) -> Select:
        return select(Event).where(Event.organizer_id == organizer_id).options(
            selectinload(Event.ticket_types),
            selectinload(Event.sessions),
        )

    async def list_owned(self, organizer_id: uuid.UUID, status: EventStatus | None) -> list[Event]:
        """
        All my events (any status), soonest first.

        THE N+1 PROBLEM, AND WHY IT CAN'T HAPPEN HERE
        The list shows each event's ticket and session counts. The naive way:
        1 query for the events, then 1 query per event for its ticket types and
        1 more for its sessions: 1 + 2N queries (50 events = 101 queries).
        selectinload does it in 3, whatever N is:
            SELECT events WHERE organizer_id = ?
            SELECT ticket_types WHERE event_id IN (...all ids...)
            SELECT schedule_sessions WHERE event_id IN (...all ids...)
        In sync SQLAlchemy, forgetting selectinload silently gives you the
        1 + 2N version via lazy loading. Here lazy="raise" makes it an error,
        and tests/test_organizer_events.py COUNTS the queries to prove it's 3.
        """
        statement = self._owned(organizer_id)
        if status is not None:
            statement = statement.where(Event.status == status)
        statement = statement.order_by(Event.starts_at, Event.id)
        return list((await self.db.scalars(statement)).all())

    async def get_owned(self, organizer_id: uuid.UUID, event_id: uuid.UUID, lock: bool = False) -> Event | None:
        """
        One of my events with its ticket types and sessions; None if it isn't mine.

        lock=True -> SELECT ... FOR UPDATE OF events: every request that CHANGES
        the event takes this lock first, so changes happen one at a time.

        Why: "check, then act" is a race. Publish checks "is it a DRAFT?" and
        delete checks "is it a DRAFT?". Without a lock, both can pass their check
        at the same moment, and a PUBLISHED event gets deleted. With the lock,
        the second request waits, then re-reads the row and sees the new status
        (populate_existing). tests/test_organizer_events.py fires both at once.

        `of=Event`: lock only the events row. (FOR UPDATE with a JOIN would try
        to lock the joined rows too, and PostgreSQL refuses FOR UPDATE on the
        nullable side of an outer join. selectinload's separate queries aren't
        locked at all.)
        """
        statement = self._owned(organizer_id).where(Event.id == event_id)
        if lock:
            statement = statement.with_for_update(of=Event).execution_options(populate_existing=True)
        return (await self.db.scalars(statement)).first()

    async def add(self, event: Event) -> Event:
        self.db.add(event)
        await self.db.flush()
        return event

    async def delete(self, event: Event) -> None:
        """
        ASYNC GOTCHA: AsyncSession.add() is a plain method, but delete() is a
        coroutine. Deleting may first need to LOAD related rows to apply
        cascades, and loading means waiting. Forgetting `await` here = the
        event is silently NOT deleted (Python warns "coroutine was never awaited").
        """
        await self.db.delete(event)
