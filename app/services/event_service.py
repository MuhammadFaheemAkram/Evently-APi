"""
EventService: the public, read-only side of events and organizers (Phase 1).

Async rule for services: a method that calls the database must be
`async def` and `await` the repository. Code that only works on data already
in memory (building the response, the price-type rule) is plain `def`. It
never waits, so it doesn't need to be a coroutine. (Kotlin: only functions
that call suspend functions need `suspend`.)
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.models import Event, Organizer, PriceType
from app.repositories import EventRepository, OrganizerRepository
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


def to_event_summary(event: Event) -> EventSummaryResponse:
    """
    Build the card by hand (instead of model_validate(event)), because three
    fields are calculated. This reads event.organizer and event.ticket_types:
    if the repository forgot to load them, lazy="raise" fails HERE, loudly.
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
    def __init__(self, db: AsyncSession):
        self.events = EventRepository(db)
        self.organizers = OrganizerRepository(db)

    async def list_events(self, filters: EventFilters, organizer_id: uuid.UUID | None = None) -> EventPage:
        now = datetime.now(UTC)
        events, total = await self.events.list_published(filters, now, organizer_id)
        items = []
        for event in events:
            items.append(to_event_summary(event))
        return EventPage(items=items, total=total, limit=filters.limit, offset=filters.offset)

    async def get_event(self, event_id: uuid.UUID) -> EventDetailResponse:
        event = await self.events.get_published(event_id)
        if event is None:
            # Drafts and cancelled events answer exactly like unknown ids.
            raise NotFoundError(f"Event {event_id} was not found.")

        # A second query, AFTER the first one finished: same session, so never
        # both at once (see app/core/database.py).
        upcoming = await self.organizers.count_upcoming_events(event.organizer_id, datetime.now(UTC))

        ticket_types = []
        for ticket_type in event.ticket_types:
            ticket_types.append(TicketTypeResponse.model_validate(ticket_type))

        summary = to_event_summary(event)
        # model_dump() -> dict of the summary fields; then add/replace the detail ones.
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
        results = []
        for session in sessions:
            results.append(ScheduleSessionResponse.model_validate(session))
        return results

    async def get_organizer(self, organizer_id: uuid.UUID) -> OrganizerResponse:
        organizer = await self.organizers.get_by_id(organizer_id)
        if organizer is None:
            raise NotFoundError(f"Organizer {organizer_id} was not found.")
        upcoming = await self.organizers.count_upcoming_events(organizer.id, datetime.now(UTC))
        return to_organizer_response(organizer, upcoming)

    async def list_organizer_events(self, organizer_id: uuid.UUID, filters: EventFilters) -> EventPage:
        # 404 for an unknown organizer, instead of an empty list that hides the typo.
        if await self.organizers.get_by_id(organizer_id) is None:
            raise NotFoundError(f"Organizer {organizer_id} was not found.")
        return await self.list_events(filters, organizer_id=organizer_id)
