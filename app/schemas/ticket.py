"""
JSON shapes for RSVPs, tickets and check-in (Phase 5).

A ticket carries a small copy of its event (title, time, place, status),
enough for the Tickets screen and the QR card without a second request.
"""

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import ConfigDict, StringConstraints

from app.models import EventStatus, LocationType, NotificationKind, TicketKind, TicketStatus
from app.schemas.common import CamelModel, Money


class RsvpCreate(CamelModel):
    """Body of POST /events/{eventId}/rsvp."""

    model_config = ConfigDict(extra="forbid")

    ticket_type_id: uuid.UUID
    attendee_note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class TicketEventInfo(CamelModel):
    id: uuid.UUID
    title: str
    status: EventStatus  # CANCELLED shows up here (with the reason)
    starts_at: datetime
    ends_at: datetime
    location_type: LocationType
    venue_name: str | None
    address: str | None
    city: str | None
    organizer_name: str
    cancellation_reason: str | None


class TicketTypeInfo(CamelModel):
    id: uuid.UUID
    kind: TicketKind
    price: Money
    currency: str


class TicketResponse(CamelModel):
    id: uuid.UUID
    # Shown as a QR code at the door; the organizer scans it (POST /organizer/check-in).
    code: str
    status: TicketStatus
    attendee_note: str | None
    created_at: datetime
    cancelled_at: datetime | None
    checked_in_at: datetime | None
    event: TicketEventInfo
    ticket_type: TicketTypeInfo
    # The online link, ONLY for an active ticket of a published event:
    # the reason it was never in the public responses.
    meeting_url: str | None


class NotificationResponse(CamelModel):
    """Phase 6: one entry of GET /me/notifications (what was actually sent)."""

    id: uuid.UUID
    kind: NotificationKind
    event_id: uuid.UUID
    title: str
    body: str
    sent_at: datetime


class CheckInRequest(CamelModel):
    model_config = ConfigDict(extra="forbid")

    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class CheckInResponse(CamelModel):
    """
    What the door scanner shows. `alreadyCheckedIn` = this code was scanned
    before: still 200 (scanners retry and people scan twice), but the
    organizer can see it, e.g. a screenshot of a ticket shared with a friend.
    """

    ticket_id: uuid.UUID
    event_title: str
    attendee_name: str
    ticket_kind: TicketKind
    status: TicketStatus
    checked_in_at: datetime
    already_checked_in: bool


class AttendeeResponse(CamelModel):
    """GET /organizer/events/{id}/attendees: who's coming."""

    ticket_id: uuid.UUID
    attendee_name: str
    attendee_email: str
    ticket_kind: TicketKind
    status: TicketStatus
    attendee_note: str | None
    registered_at: datetime
    checked_in_at: datetime | None
