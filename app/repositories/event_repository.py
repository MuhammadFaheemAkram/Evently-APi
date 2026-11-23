"""
EventRepository: every database query for events (and their sessions).

The same rules as SpendWise's repositories (only talk to the database, never
commit, never raise HTTP errors), plus the async ones:

  1. Every method is `async def`, and every database call is AWAITED:
         SpendWise:  self.db.scalars(statement).all()
         Evently:    (await self.db.scalars(statement)).all()
     The `await` is on the call that TALKS to PostgreSQL. `.all()` only
     reads rows that have already arrived, so it isn't awaited.
     The brackets matter: `await self.db.scalars(statement).all()` would try
     to call .all() on the coroutine object before awaiting it.

  2. Relationships are loaded EXPLICITLY (the models use lazy="raise"):
         joinedload(Event.organizer)      many-to-one: one JOIN in the same query
         selectinload(Event.ticket_types) one-to-many: ONE extra query for ALL
                                          events of the page:
                                          SELECT ... WHERE event_id IN (...)
     Why not joinedload for ticket types too? A JOIN repeats each event row
     once per ticket type (3 ticket types = 3 copies of the event row, with
     its long description). selectinload sends the event rows once.

  3. Queries on one session run ONE AFTER ANOTHER, never with asyncio.gather
     (one session = one connection = one query at a time).
"""

import uuid
from datetime import datetime

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.models import Event, EventStatus, ScheduleSession
from app.schemas import EventFilters


class EventRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _published_events(self, filters: EventFilters, organizer_id: uuid.UUID | None, now: datetime) -> Select:
        """
        The WHERE part shared by the list and the count. Builds a statement
        object only: nothing is sent to PostgreSQL here, so this is a plain `def`.
        """
        statement = select(Event).where(Event.status == EventStatus.PUBLISHED)

        if not filters.include_past:
            # "Upcoming" = not finished yet, so an event that is happening
            # right now is still listed.
            statement = statement.where(Event.ends_at > now)
        if organizer_id is not None:
            statement = statement.where(Event.organizer_id == organizer_id)
        if filters.category is not None:
            statement = statement.where(Event.category == filters.category)
        if filters.city is not None:
            statement = statement.where(func.lower(Event.city) == filters.city.strip().lower())
        if filters.featured is not None:
            statement = statement.where(Event.is_featured == filters.featured)
        if filters.starts_from is not None:
            statement = statement.where(Event.starts_at >= filters.starts_from)
        if filters.starts_before is not None:
            statement = statement.where(Event.starts_at < filters.starts_before)
        return statement

    async def list_published(
        self,
        filters: EventFilters,
        now: datetime,
        organizer_id: uuid.UUID | None = None,
    ) -> tuple[list[Event], int]:
        """One page of published events + how many match in total."""
        base = self._published_events(filters, organizer_id, now)

        # Query 1: the total. `await` = suspend until PostgreSQL answers.
        count_statement = select(func.count()).select_from(base.subquery())
        total = await self.db.scalar(count_statement)

        # Query 2: the page. Sorted by start time; `id` breaks ties so the
        # order is always the same (two events starting at 18:00 can't swap
        # places between page 1 and page 2).
        page_statement = (
            base.options(joinedload(Event.organizer), selectinload(Event.ticket_types))
            .order_by(Event.starts_at, Event.id)
            .limit(filters.limit)
            .offset(filters.offset)
        )
        result = await self.db.scalars(page_statement)
        # (Query 3, sent by selectinload inside the same await: the ticket types.)
        return list(result.all()), total or 0

    async def get_published(self, event_id: uuid.UUID) -> Event | None:
        """One PUBLISHED event with its organizer and ticket types; None for drafts/cancelled/unknown."""
        statement = (
            select(Event)
            .where(Event.id == event_id, Event.status == EventStatus.PUBLISHED)
            .options(joinedload(Event.organizer), selectinload(Event.ticket_types))
        )
        result = await self.db.scalars(statement)
        return result.first()

    async def is_published(self, event_id: uuid.UUID) -> bool:
        statement = select(Event.id).where(Event.id == event_id, Event.status == EventStatus.PUBLISHED)
        return (await self.db.scalar(statement)) is not None

    async def list_sessions(self, event_id: uuid.UUID) -> list[ScheduleSession]:
        statement = (
            select(ScheduleSession)
            .where(ScheduleSession.event_id == event_id)
            .order_by(ScheduleSession.starts_at, ScheduleSession.id)
        )
        result = await self.db.scalars(statement)
        return list(result.all())
