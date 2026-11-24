"""
EventRepository: the PUBLIC event queries (Phase 1, extended in Phase 4).

The async rules from Phase 1 still apply:
  1. `await` the call that talks to PostgreSQL: (await self.db.scalars(stmt)).all()
  2. Relationships are loaded EXPLICITLY (joinedload / selectinload); models are lazy="raise"
  3. Queries on one session run one after another, never with asyncio.gather

PHASE 4 adds:
  - full-text search (`q`): the generated `search_vector` column + GIN index
    (it includes the organizer's name, via the denormalized events.organizer_name)
  - `price` and `location` filters
  - cursor paging: WHERE (starts_at, id) > (cursor) ORDER BY starts_at, id LIMIT n + 1
  - `saved_by`: the same list, limited to one user's saved events
"""

import uuid
from datetime import datetime

from sqlalchemy import Select, func, literal_column, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.core.cursor import decode_cursor
from app.models import Event, EventStatus, PriceType, SavedEvent, ScheduleSession, Ticket, TicketStatus, TicketType
from app.schemas import EventFilters

# The text-search configuration: English stemming ("workshops" -> "workshop")
# and stop words ("the", "and" ignored). Written as SQL, not a bound
# parameter, so PostgreSQL sees the type `regconfig` it expects.
ENGLISH = literal_column("'english'::regconfig")


def search_condition(q: str):
    """
    Events whose search document (title, description, venue, city, organizer)
    matches the user's words. ONE document per event, so "guild -android"
    and "guild kotlin" judge all of an event's words together.

    websearch_to_tsquery understands what people type into search boxes:
        android workshop      -> both words (AND)
        "design systems"      -> that exact phrase
        music -live           -> music, but not live
        android or kotlin     -> either
    and never raises a syntax error on odd input (to_tsquery would).

    `@@` means "this tsvector matches this tsquery".
    """
    query = func.websearch_to_tsquery(ENGLISH, q)
    return Event.search_vector.op("@@")(query)


class EventRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _published_events(
        self,
        filters: EventFilters,
        now: datetime,
        organizer_id: uuid.UUID | None,
        saved_by: uuid.UUID | None,
        user_id: uuid.UUID | None = None,
    ) -> Select:
        """The WHERE part. Builds a statement object only (no database work, plain `def`)."""
        statement = select(Event).where(Event.status == EventStatus.PUBLISHED)

        if not filters.include_past:
            # "Upcoming" = not finished yet, so an event happening right now is still listed.
            statement = statement.where(Event.ends_at > now)
        if organizer_id is not None:
            statement = statement.where(Event.organizer_id == organizer_id)
        if saved_by is not None:
            saved_ids = select(SavedEvent.event_id).where(SavedEvent.user_id == saved_by)
            statement = statement.where(Event.id.in_(saved_ids))
        if filters.rsvped is not None and user_id is not None:
            # Phase 5: events I hold an ACTIVE ticket for (or the opposite).
            my_events = select(Ticket.event_id).where(
                Ticket.user_id == user_id,
                Ticket.status.in_((TicketStatus.REGISTERED, TicketStatus.CHECKED_IN)),
            )
            if filters.rsvped:
                statement = statement.where(Event.id.in_(my_events))
            else:
                statement = statement.where(Event.id.not_in(my_events))
        if filters.q is not None:
            statement = statement.where(search_condition(filters.q))
        if filters.category is not None:
            statement = statement.where(Event.category == filters.category)
        if filters.city is not None:
            statement = statement.where(func.lower(Event.city) == filters.city.strip().lower())
        if filters.featured is not None:
            statement = statement.where(Event.is_featured == filters.featured)
        if filters.location is not None:
            statement = statement.where(Event.location_type == filters.location)
        if filters.price is not None:
            # .any() = EXISTS (SELECT 1 FROM ticket_types WHERE event_id = events.id AND price > 0):
            # a correlated subquery, evaluated per event row, stopping at the first match.
            has_paid_ticket = Event.ticket_types.any(TicketType.price > 0)
            if filters.price == PriceType.PAID:
                statement = statement.where(has_paid_ticket)
            else:
                statement = statement.where(~has_paid_ticket)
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
        saved_by: uuid.UUID | None = None,
        user_id: uuid.UUID | None = None,
    ) -> list[Event]:
        """
        Up to `limit + 1` events AFTER the cursor. The service shows `limit` of
        them; the extra one only answers "is there a next page?". That's
        cheaper than a COUNT(*) over every match.
        """
        statement = self._published_events(filters, now, organizer_id, saved_by, user_id)
        if filters.cursor is not None:
            cursor_starts_at, cursor_id = decode_cursor(filters.cursor)
            # A ROW comparison: (a, b) > (x, y) means a > x, or a = x and b > y.
            # Exactly "comes after" in ORDER BY a, b, and PostgreSQL can answer it
            # from the (starts_at, id) index.
            statement = statement.where(tuple_(Event.starts_at, Event.id) > tuple_(cursor_starts_at, cursor_id))

        statement = (
            statement.options(joinedload(Event.organizer), selectinload(Event.ticket_types))
            .order_by(Event.starts_at, Event.id)
            .limit(filters.limit + 1)
        )
        return list((await self.db.scalars(statement)).all())

    async def get_published(self, event_id: uuid.UUID) -> Event | None:
        """One PUBLISHED event with its organizer and ticket types; None for drafts/cancelled/unknown."""
        statement = (
            select(Event)
            .where(Event.id == event_id, Event.status == EventStatus.PUBLISHED)
            .options(joinedload(Event.organizer), selectinload(Event.ticket_types))
        )
        return (await self.db.scalars(statement)).first()

    async def is_published(self, event_id: uuid.UUID) -> bool:
        statement = select(Event.id).where(Event.id == event_id, Event.status == EventStatus.PUBLISHED)
        return (await self.db.scalar(statement)) is not None

    async def list_sessions(self, event_id: uuid.UUID) -> list[ScheduleSession]:
        statement = (
            select(ScheduleSession)
            .where(ScheduleSession.event_id == event_id)
            .order_by(ScheduleSession.starts_at, ScheduleSession.id)
        )
        return list((await self.db.scalars(statement)).all())

    async def is_published_session(self, session_id: uuid.UUID) -> bool:
        """A session that belongs to a PUBLISHED event (only those can be bookmarked)."""
        statement = (
            select(ScheduleSession.id)
            .join(Event, Event.id == ScheduleSession.event_id)
            .where(ScheduleSession.id == session_id, Event.status == EventStatus.PUBLISHED)
        )
        return (await self.db.scalar(statement)) is not None
