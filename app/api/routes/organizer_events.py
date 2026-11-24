"""
The logged-in ORGANIZER's events (under /api/v1). ORGANIZER role only (403
otherwise), and only THEIR events (another organizer's event id -> 404).

Events
    GET    /organizer/events                 my events, any status (?status=DRAFT|PUBLISHED|CANCELLED)
    POST   /organizer/events                 create a DRAFT                         -> 201
    GET    /organizer/events/{id}            everything, incl. meetingUrl and sold counts
    PATCH  /organizer/events/{id}            edit (drafts freely; published until they start)
    DELETE /organizer/events/{id}            drafts only                            -> 204
    POST   /organizer/events/{id}/publish    DRAFT -> PUBLISHED (422 lists everything missing)
    POST   /organizer/events/{id}/cancel     PUBLISHED -> CANCELLED, with a reason
    GET    /organizer/events/{id}/attendees  Phase 5: who holds tickets (incl. cancelled, checked in)

Ticket types and sessions (children of one event)
    POST   /organizer/events/{id}/ticket-types               -> 201
    PATCH  /organizer/events/{id}/ticket-types/{ticketTypeId}
    DELETE /organizer/events/{id}/ticket-types/{ticketTypeId} -> 204
    POST   /organizer/events/{id}/sessions                   -> 201
    PATCH  /organizer/events/{id}/sessions/{sessionId}
    DELETE /organizer/events/{id}/sessions/{sessionId}       -> 204

WHY "POST /publish" AND NOT "PATCH {"status": "PUBLISHED"}"?
Publishing is not "set a field": it runs a checklist, stamps publishedAt,
and (Phase 6) may notify people. A named ACTION endpoint makes each
transition explicit, gives it its own rules and errors, and can't be
abused to jump straight from DRAFT to CANCELLED. PATCH stays for plain data.
"""

import uuid

from fastapi import APIRouter, status

from app.api.deps import OrganizerEventServiceDep
from app.models import EventStatus
from app.schemas import (
    AttendeeResponse,
    EventCancel,
    EventCreate,
    EventUpdate,
    OrganizerEventResponse,
    OrganizerEventSummary,
    OrganizerSessionResponse,
    OrganizerTicketTypeResponse,
    SessionCreate,
    SessionUpdate,
    TicketTypeCreate,
    TicketTypeUpdate,
)

router = APIRouter(prefix="/organizer/events", tags=["Organizer (me): events"])


@router.get("", response_model=list[OrganizerEventSummary])
async def list_my_events(service: OrganizerEventServiceDep, status: EventStatus | None = None):
    return await service.list_events(status)


@router.post("", response_model=OrganizerEventResponse, status_code=status.HTTP_201_CREATED)
async def create_event(event_in: EventCreate, service: OrganizerEventServiceDep):
    """Creates a **DRAFT** (not visible to the public). It may be incomplete; publishing checks everything."""
    return await service.create_event(event_in)


@router.get("/{event_id}", response_model=OrganizerEventResponse)
async def get_my_event(event_id: uuid.UUID, service: OrganizerEventServiceDep):
    return await service.get_event(event_id)


@router.patch("/{event_id}", response_model=OrganizerEventResponse)
async def update_event(event_id: uuid.UUID, event_in: EventUpdate, service: OrganizerEventServiceDep):
    """
    Only the fields sent change; `null` clears optional fields (venue, address,
    city, meetingUrl, bannerUrl). **409** cancelled or already started ·
    **422** the result is invalid (or would leave a published event incomplete).
    """
    return await service.update_event(event_id, event_in)


@router.delete("/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_event(event_id: uuid.UUID, service: OrganizerEventServiceDep):
    """Drafts only. **409** for published or cancelled events."""
    await service.delete(event_id)


@router.post("/{event_id}/publish", response_model=OrganizerEventResponse)
async def publish_event(event_id: uuid.UUID, service: OrganizerEventServiceDep):
    """
    DRAFT -> PUBLISHED. **422** with `errors` listing EVERY missing piece
    (ticket types, venue/city/address or meeting link, a future start, ...).
    """
    return await service.publish(event_id)


@router.post("/{event_id}/cancel", response_model=OrganizerEventResponse)
async def cancel_event(event_id: uuid.UUID, body: EventCancel, service: OrganizerEventServiceDep):
    """PUBLISHED -> CANCELLED. The `reason` is kept for ticket holders. **409** from any other state."""
    return await service.cancel(event_id, body.reason)


@router.get("/{event_id}/attendees", response_model=list[AttendeeResponse])
async def list_attendees(event_id: uuid.UUID, service: OrganizerEventServiceDep):
    """Everyone with a ticket, in booking order (cancelled and checked-in ones too)."""
    return await service.list_attendees(event_id)


# ----------------------------------------------------------- ticket types


@router.post(
    "/{event_id}/ticket-types",
    response_model=OrganizerTicketTypeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_ticket_type(event_id: uuid.UUID, ticket_type_in: TicketTypeCreate, service: OrganizerEventServiceDep):
    """**409** if the event already has this kind."""
    return await service.add_ticket_type(event_id, ticket_type_in)


@router.patch("/{event_id}/ticket-types/{ticket_type_id}", response_model=OrganizerTicketTypeResponse)
async def update_ticket_type(
    event_id: uuid.UUID,
    ticket_type_id: uuid.UUID,
    ticket_type_in: TicketTypeUpdate,
    service: OrganizerEventServiceDep,
):
    """Capacity never below `sold` (422); price fixed once anything is sold (409)."""
    return await service.update_ticket_type(event_id, ticket_type_id, ticket_type_in)


@router.delete("/{event_id}/ticket-types/{ticket_type_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_ticket_type(event_id: uuid.UUID, ticket_type_id: uuid.UUID, service: OrganizerEventServiceDep):
    await service.delete_ticket_type(event_id, ticket_type_id)


# --------------------------------------------------------------- sessions


@router.post("/{event_id}/sessions", response_model=OrganizerSessionResponse, status_code=status.HTTP_201_CREATED)
async def add_session(event_id: uuid.UUID, session_in: SessionCreate, service: OrganizerEventServiceDep):
    """**422** if the session isn't inside the event's start/end time."""
    return await service.add_session(event_id, session_in)


@router.patch("/{event_id}/sessions/{session_id}", response_model=OrganizerSessionResponse)
async def update_session(
    event_id: uuid.UUID,
    session_id: uuid.UUID,
    session_in: SessionUpdate,
    service: OrganizerEventServiceDep,
):
    return await service.update_session(event_id, session_id, session_in)


@router.delete("/{event_id}/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(event_id: uuid.UUID, session_id: uuid.UUID, service: OrganizerEventServiceDep):
    await service.delete_session(event_id, session_id)
