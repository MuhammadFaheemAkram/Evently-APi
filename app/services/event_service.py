"""
EventService: the public side of events and organizers (Phase 1), plus Phase 4's
search, cursor paging and PER-USER FLAGS.

The service is built with an OPTIONAL user (app/api/deps.py OptionalUser):
  - anonymous  -> the same answer for everyone; isSaved / isBookmarked are false
  - logged in  -> the same events, plus that user's flags
The events themselves never change per user; only the flags do. Building the
flags is ONE extra query per page (see UserStateRepository), never one per event.

Async rule for services (Phase 1): `async def` only for methods that wait
(database); plain `def` for code that works on data already in memory.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cursor import encode_cursor
from app.core.exceptions import NotFoundError, UnauthorizedError
from app.models import Event, Organizer, PriceType, User
from app.repositories import EventRepository, OrganizerRepository, TicketRepository, UserStateRepository
from app.schemas import (
    EventDetailResponse,
    EventFilters,
    EventPage,
    EventSummaryResponse,
    OrganizerResponse,
    OrganizerSummaryResponse,
    ScheduleSessionResponse,
    TicketTypeResponse,
)


def price_type_of(event: Event) -> PriceType:
    """FREE if every ticket costs nothing (or none are on sale yet), otherwise PAID."""
    for ticket_type in event.ticket_types:
        if ticket_type.price > 0:
            return PriceType.PAID
    return PriceType.FREE


def attendee_count_of(event: Event) -> int:
    total = 0
    for ticket_type in event.ticket_types:
        total += ticket_type.sold
    return total


def seats_left_of(event: Event) -> int:
    total = 0
    for ticket_type in event.ticket_types:
        total += ticket_type.seats_left
    return total


def to_event_summary(event: Event, is_saved: bool = False, is_rsvped: bool = False) -> EventSummaryResponse:
    """
    Build the card by hand, because several fields are calculated. Reads
    event.organizer and event.ticket_types: if the repository forgot to load
    them, lazy="raise" fails HERE, loudly.
    """
    return EventSummaryResponse(
        id=event.id,
        title=event.title,
        category=event.category,
        starts_at=event.starts_at,
        ends_at=event.ends_at,
        location_type=event.location_type,
        venue_name=event.venue_name,
        city=event.city,
        banner_url=event.banner_url,
        is_featured=event.is_featured,
        organizer=OrganizerSummaryResponse.model_validate(event.organizer),
        price_type=price_type_of(event),
        attendee_count=attendee_count_of(event),
        seats_left=seats_left_of(event),
        is_saved=is_saved,
        is_rsvped=is_rsvped,
    )


def to_organizer_response(organizer: Organizer, upcoming_event_count: int) -> OrganizerResponse:
    return OrganizerResponse(
        id=organizer.id,
        name=organizer.name,
        bio=organizer.bio,
        avatar_url=organizer.avatar_url,
        upcoming_event_count=upcoming_event_count,
    )


class EventService:
    def __init__(self, db: AsyncSession, user: User | None = None):
        self.user = user
        self.events = EventRepository(db)
        self.organizers = OrganizerRepository(db)
        self.user_state = UserStateRepository(db)
        self.tickets = TicketRepository(db)

    async def _flags(self, events: list[Event]) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
        """(saved ids, rsvped ids) for a page: two queries per page, none when anonymous."""
        if self.user is None:
            return set(), set()
        event_ids = []
        for event in events:
            event_ids.append(event.id)
        saved = await self.user_state.saved_event_ids(self.user.id, event_ids)
        rsvped = await self.tickets.rsvped_event_ids(self.user.id, event_ids)
        return saved, rsvped

    async def list_events(
        self,
        filters: EventFilters,
        organizer_id: uuid.UUID | None = None,
        saved_by: uuid.UUID | None = None,
    ) -> EventPage:
        if filters.rsvped is not None and self.user is None:
            raise UnauthorizedError("Log in to filter by your RSVPs.")
        user_id = self.user.id if self.user is not None else None
        rows = await self.events.list_published(filters, datetime.now(UTC), organizer_id, saved_by, user_id)

        # The repository fetched limit + 1 rows: the extra one only proves a next page exists.
        has_more = len(rows) > filters.limit
        page = rows[: filters.limit]
        next_cursor = None
        if has_more:
            last = page[-1]
            next_cursor = encode_cursor(last.starts_at, last.id)

        saved_ids, rsvped_ids = await self._flags(page)
        items = []
        for event in page:
            items.append(to_event_summary(event, is_saved=event.id in saved_ids, is_rsvped=event.id in rsvped_ids))
        return EventPage(items=items, next_cursor=next_cursor, limit=filters.limit)

    async def get_event(self, event_id: uuid.UUID) -> EventDetailResponse:
        event = await self.events.get_published(event_id)
        if event is None:
            raise NotFoundError(f"Event {event_id} was not found.")

        # Further queries AFTER the first finished: same session, so never in parallel.
        upcoming = await self.organizers.count_upcoming_events(event.organizer_id, datetime.now(UTC))
        saved_ids, rsvped_ids = await self._flags([event])

        ticket_types = []
        for ticket_type in event.ticket_types:
            ticket_types.append(TicketTypeResponse.model_validate(ticket_type))

        summary = to_event_summary(event, is_saved=event.id in saved_ids, is_rsvped=event.id in rsvped_ids)
        return EventDetailResponse(
            **summary.model_dump(exclude={"organizer"}),
            organizer=to_organizer_response(event.organizer, upcoming),
            description=event.description,
            address=event.address,
            ticket_types=ticket_types,
        )

    async def list_sessions(self, event_id: uuid.UUID) -> list[ScheduleSessionResponse]:
        if not await self.events.is_published(event_id):
            raise NotFoundError(f"Event {event_id} was not found.")
        sessions = await self.events.list_sessions(event_id)

        bookmarked_ids: set[uuid.UUID] = set()
        if self.user is not None:
            session_ids = []
            for session in sessions:
                session_ids.append(session.id)
            bookmarked_ids = await self.user_state.bookmarked_session_ids(self.user.id, session_ids)

        results = []
        for session in sessions:
            response = ScheduleSessionResponse.model_validate(session)
            response.is_bookmarked = session.id in bookmarked_ids
            results.append(response)
        return results

    async def get_organizer(self, organizer_id: uuid.UUID) -> OrganizerResponse:
        organizer = await self.organizers.get_by_id(organizer_id)
        if organizer is None:
            raise NotFoundError(f"Organizer {organizer_id} was not found.")
        upcoming = await self.organizers.count_upcoming_events(organizer.id, datetime.now(UTC))
        return to_organizer_response(organizer, upcoming)

    async def list_organizer_events(self, organizer_id: uuid.UUID, filters: EventFilters) -> EventPage:
        if await self.organizers.get_by_id(organizer_id) is None:
            raise NotFoundError(f"Organizer {organizer_id} was not found.")
        return await self.list_events(filters, organizer_id=organizer_id)
