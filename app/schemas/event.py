"""
JSON shapes for events, organizers, ticket types and sessions (Phase 1: read only).

Two sizes of event, as in most mobile APIs:

  EventSummaryResponse  a card in a list (Discover, search results)
  EventDetailResponse   the Event Detail screen: everything in the summary
                        + description, address, full organizer, ticket types

Field names follow the Android app's EventDto where one exists
(venueName, city, bannerUrl, isFeatured, attendeeCount, priceType).
Times are ISO 8601 in UTC ("2026-11-26T18:00:00Z"); the app converts them
to epoch millis / the phone's time zone.
"""

import uuid
from datetime import datetime

from pydantic import AwareDatetime, Field

from app.models import EventCategory, LocationType, PriceType, TicketKind
from app.schemas.common import CamelModel, Money


class OrganizerSummaryResponse(CamelModel):
    """The organizer as shown on an event card."""

    id: uuid.UUID
    name: str
    avatar_url: str | None


class OrganizerResponse(CamelModel):
    """GET /organizers/{id}: the Organizer Profile screen."""

    id: uuid.UUID
    name: str
    bio: str
    avatar_url: str | None
    # Calculated (COUNT in SQL), not stored: the app's `totalEvents`.
    upcoming_event_count: int


class TicketTypeResponse(CamelModel):
    id: uuid.UUID
    kind: TicketKind
    price: Money
    currency: str
    capacity: int
    # capacity - sold. The app shows "12 seats left" / "Sold out".
    seats_left: int


class EventSummaryResponse(CamelModel):
    """One event card."""

    id: uuid.UUID
    title: str
    category: EventCategory
    starts_at: datetime
    ends_at: datetime
    location_type: LocationType
    venue_name: str | None
    city: str | None
    banner_url: str | None
    is_featured: bool
    organizer: OrganizerSummaryResponse
    # The next three are CALCULATED from the ticket types (see event_service.py).
    price_type: PriceType
    attendee_count: int
    seats_left: int


class EventDetailResponse(EventSummaryResponse):
    """
    The Event Detail screen. Inherits every summary field, adds the rest.
    `meeting_url` is deliberately NOT here: online links are for ticket holders.
    """

    description: str
    address: str | None
    organizer: OrganizerResponse  # the full organizer, with bio (replaces the summary)
    ticket_types: list[TicketTypeResponse]


class EventPage(CamelModel):
    """
    One page of events: {"items": [...], "total": 8, "limit": 20, "offset": 0}.
    Offset paging, as in SpendWise. Phase 4 replaces it with CURSOR paging,
    which stays correct while new events are being published.
    """

    items: list[EventSummaryResponse]
    total: int
    limit: int
    offset: int


class ScheduleSessionResponse(CamelModel):
    """One agenda item (GET /events/{id}/sessions)."""

    id: uuid.UUID
    title: str
    speaker_name: str | None
    starts_at: datetime
    ends_at: datetime


class EventFilters(CamelModel):
    """
    The query parameters of GET /events, as ONE object (FastAPI 0.115+ can
    read a Pydantic model from the query string: `filters: Annotated[EventFilters, Query()]`).

    Example: /api/v1/events?category=TECHNOLOGY&city=san francisco&from=2026-12-01T00:00:00Z&limit=10

    AwareDatetime (as in SpendWise): "2026-12-01T00:00:00" without a time
    zone is REJECTED with 422. A time without a zone means a different moment
    in Karachi and in San Francisco; the client must say which it means.
    """

    category: EventCategory | None = None
    city: str | None = Field(default=None, min_length=1, max_length=100, description="Case-insensitive, exact city name.")
    featured: bool | None = Field(default=None, description="true = only featured events.")
    starts_from: AwareDatetime | None = Field(default=None, alias="from", description="Events starting at or after this moment.")
    starts_before: AwareDatetime | None = Field(default=None, alias="to", description="Events starting before this moment.")
    include_past: bool = Field(default=False, description="By default, events that have already ended are hidden.")
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
