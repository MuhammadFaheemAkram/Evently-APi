"""
JSON shapes for the ORGANIZER side of events (Phase 3): /api/v1/organizer/events/...

Compared with the public shapes (app/schemas/event.py), the organizer sees
MORE about their own events:
  - status, publishedAt, cancelledAt, cancellationReason
  - meetingUrl (private to the organizer and, later, ticket holders)
  - `sold` per ticket type
  - drafts and cancelled events

TWO LEVELS OF VALIDATION
  - Here (Pydantic): the shape of ONE request. Types, lengths, "ends after
    starts" within the same body. Fails with 422 VALIDATION_ERROR.
  - In the service: rules that need the database or the event's current
    state. "Can't publish without ticket types", "can't lower capacity below
    what's sold". Fails with 409 / 422 BUSINESS_RULE.
"""

import uuid
from datetime import datetime
from typing import Annotated, Self

from pydantic import AwareDatetime, ConfigDict, Field, StringConstraints, model_validator

from app.models import EventCategory, EventStatus, LocationType, TicketKind
from app.schemas.common import CamelModel, Money

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=5000)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
Address = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
City = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Url = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500, pattern=r"^https?://\S+$")]
CurrencyCode = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{3}$")]
PositiveCapacity = Annotated[int, Field(gt=0, le=100_000)]
NonNegativeMoney = Annotated[Money, Field(ge=0)]


def check_ends_after_starts(starts_at: datetime | None, ends_at: datetime | None) -> None:
    if starts_at is not None and ends_at is not None and ends_at <= starts_at:
        raise ValueError("endsAt must be after startsAt")


# ------------------------------------------------------------------- events


class EventCreate(CamelModel):
    """
    Body of POST /organizer/events: creates a DRAFT.

    A draft may be incomplete (no venue yet, no ticket types yet): organizers
    build events step by step. The full checklist runs at PUBLISH time.
    """

    model_config = ConfigDict(extra="forbid")

    title: Title
    description: Description = ""
    category: EventCategory
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    location_type: LocationType
    venue_name: ShortText | None = None
    address: Address | None = None
    city: City | None = None
    meeting_url: Url | None = None
    banner_url: Url | None = None

    @model_validator(mode="after")
    def ends_after_starts(self) -> Self:
        check_ends_after_starts(self.starts_at, self.ends_at)
        return self


class EventUpdate(CamelModel):
    """
    Body of PATCH /organizer/events/{id}. Only the fields sent change.

    "endsAt after startsAt" can only be checked here when BOTH are sent.
    With just one ({"endsAt": ...}), the other comes from the database, so
    the service checks the MERGED result. A classic PATCH trap: validating
    the patch alone is not enough.
    """

    model_config = ConfigDict(extra="forbid")

    title: Title | None = None
    description: Description | None = None
    category: EventCategory | None = None
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None
    location_type: LocationType | None = None
    venue_name: ShortText | None = None
    address: Address | None = None
    city: City | None = None
    meeting_url: Url | None = None
    banner_url: Url | None = None

    @model_validator(mode="after")
    def ends_after_starts(self) -> Self:
        check_ends_after_starts(self.starts_at, self.ends_at)
        return self


class EventCancel(CamelModel):
    """Body of POST /organizer/events/{id}/cancel. The reason goes to ticket holders."""

    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


# ------------------------------------------------------------- ticket types


class TicketTypeCreate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    kind: TicketKind
    price: NonNegativeMoney
    currency: CurrencyCode = "USD"
    capacity: PositiveCapacity

    @model_validator(mode="after")
    def free_costs_nothing(self) -> Self:
        # Same rule as the database CHECK, but with a friendly 422 message.
        if self.kind == TicketKind.FREE and self.price != 0:
            raise ValueError("A FREE ticket must have price 0")
        if self.kind != TicketKind.FREE and self.price == 0:
            raise ValueError("A paid ticket kind needs a price above 0 (use kind FREE for free tickets)")
        return self


class TicketTypeUpdate(CamelModel):
    """Only price and capacity can change; the kind is the ticket type's identity."""

    model_config = ConfigDict(extra="forbid")

    price: NonNegativeMoney | None = None
    capacity: PositiveCapacity | None = None


class OrganizerTicketTypeResponse(CamelModel):
    id: uuid.UUID
    kind: TicketKind
    price: Money
    currency: str
    capacity: int
    sold: int
    seats_left: int


# ----------------------------------------------------------------- sessions


class SessionCreate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    title: Title
    speaker_name: ShortText | None = None
    starts_at: AwareDatetime
    ends_at: AwareDatetime

    @model_validator(mode="after")
    def ends_after_starts(self) -> Self:
        check_ends_after_starts(self.starts_at, self.ends_at)
        return self


class SessionUpdate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    title: Title | None = None
    speaker_name: ShortText | None = None
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def ends_after_starts(self) -> Self:
        check_ends_after_starts(self.starts_at, self.ends_at)
        return self


class OrganizerSessionResponse(CamelModel):
    id: uuid.UUID
    title: str
    speaker_name: str | None
    starts_at: datetime
    ends_at: datetime


# ---------------------------------------------------------------- responses


class OrganizerEventSummary(CamelModel):
    """One row of GET /organizer/events (the organizer's dashboard list)."""

    id: uuid.UUID
    title: str
    status: EventStatus
    category: EventCategory
    starts_at: datetime
    ends_at: datetime
    attendee_count: int
    seats_left: int
    ticket_type_count: int
    session_count: int


class OrganizerEventResponse(CamelModel):
    """Everything about one of MY events."""

    id: uuid.UUID
    title: str
    description: str
    category: EventCategory
    status: EventStatus
    starts_at: datetime
    ends_at: datetime
    location_type: LocationType
    venue_name: str | None
    address: str | None
    city: str | None
    meeting_url: str | None
    banner_url: str | None
    is_featured: bool
    published_at: datetime | None
    cancelled_at: datetime | None
    cancellation_reason: str | None
    created_at: datetime
    updated_at: datetime
    attendee_count: int
    ticket_types: list[OrganizerTicketTypeResponse]
    sessions: list[OrganizerSessionResponse]
