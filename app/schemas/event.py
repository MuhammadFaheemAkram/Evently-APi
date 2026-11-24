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

from pydantic import AwareDatetime, Field, field_validator

from app.core.cursor import decode_cursor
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
    # PHASE 4/5: PER-USER. True only for the LOGGED-IN user; always false for
    # anonymous requests. isRsvped = holds an ACTIVE ticket (registered or checked in).
    is_saved: bool = False
    is_rsvped: bool = False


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
    One page of events: {"items": [...], "nextCursor": "eyJzIjoi...", "limit": 20}.

    PHASE 4: CURSOR paging replaced Phase 1's offset/total (see app/core/cursor.py).
    To get the next page, send ?cursor=<nextCursor> with the SAME filters.
    nextCursor is null on the last page. There's no `total`: counting every
    match on every page is the expensive part of offset paging, and an
    endless list doesn't need it. (Android Paging 3 doesn't either.)
    """

    items: list[EventSummaryResponse]
    next_cursor: str | None
    limit: int


class ScheduleSessionResponse(CamelModel):
    """One agenda item (GET /events/{id}/sessions)."""

    id: uuid.UUID
    title: str
    speaker_name: str | None
    starts_at: datetime
    ends_at: datetime
    # PHASE 4: per-user, false for anonymous requests.
    is_bookmarked: bool = False


class BookmarkedSessionResponse(ScheduleSessionResponse):
    """GET /me/bookmarks: "my agenda" across events, with the event it belongs to."""

    event_id: uuid.UUID
    event_title: str


class EventFilters(CamelModel):
    """
    The query parameters of GET /events, as ONE object (FastAPI 0.115+ can
    read a Pydantic model from the query string: `filters: Annotated[EventFilters, Query()]`).

    Example: /api/v1/events?q=android workshop&category=TECHNOLOGY&price=FREE&limit=10

    PHASE 4: `q` (full-text search), `price`, `location`, and `cursor` (instead of offset).

    AwareDatetime (as in SpendWise): "2026-12-01T00:00:00" without a time
    zone is REJECTED with 422. A time without a zone means a different moment
    in Karachi and in San Francisco; the client must say which it means.
    """

    q: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description='Search title, description, venue, city and organizer. Web-style: "exact phrase", -exclude, or.',
    )
    category: EventCategory | None = None
    city: str | None = Field(default=None, min_length=1, max_length=100, description="Case-insensitive, exact city name.")
    featured: bool | None = Field(default=None, description="true = only featured events.")
    starts_from: AwareDatetime | None = Field(default=None, alias="from", description="Events starting at or after this moment.")
    starts_before: AwareDatetime | None = Field(default=None, alias="to", description="Events starting before this moment.")
    price: PriceType | None = Field(default=None, description="FREE = no paid tickets; PAID = at least one.")
    rsvped: bool | None = Field(
        default=None,
        description="Phase 5, needs login: true = only events I hold a ticket for; false = only the others.",
    )
    location: LocationType | None = Field(default=None, description="ONLINE, OFFLINE or HYBRID.")
    include_past: bool = Field(default=False, description="By default, events that have already ended are hidden.")
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=200, description="nextCursor from the previous page.")

    @field_validator("cursor")
    @classmethod
    def check_cursor(cls, value: str | None) -> str | None:
        """A broken cursor is a 422 on the `cursor` field, before any query runs."""
        if value is not None:
            decode_cursor(value)  # raises ValueError -> 422
        return value
