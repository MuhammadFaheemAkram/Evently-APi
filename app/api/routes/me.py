"""
The logged-in user's personal lists (under /api/v1), Phase 4. Any role.

    GET    /me/saved-events               my saved events (same filters + cursor as /events)
    PUT    /me/saved-events/{eventId}     save     -> 204  (again: still 204)
    DELETE /me/saved-events/{eventId}     unsave   -> 204  (not saved: still 204)
    GET    /me/bookmarks                  my bookmarked sessions across events, in time order
    PUT    /me/bookmarks/{sessionId}      bookmark -> 204
    DELETE /me/bookmarks/{sessionId}      remove   -> 204

Phase 5:
    GET    /me/tickets?when=upcoming|past my tickets (with their event and QR code)
    GET    /me/tickets/{ticketId}
    POST   /me/tickets/{ticketId}/cancel  gives the seat back; repeating it is harmless

Phase 6:
    GET    /me/notifications              what was sent to me (the inbox), newest first

WHY PUT AND DELETE, NOT POST
"Saved" is a yes/no STATE of (me, event). PUT means "make it so", and doing it
twice leaves the same state: IDEMPOTENT. A POST would mean "create another
one", and a retry after a timeout would raise the question "did the first
one work?". With PUT the app simply retries. (Android: a heart button that
can be tapped twice, or retried by WorkManager, without breaking anything.)
"""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Query, status

from app.api.deps import BookingServiceDep, MeServiceDep
from app.schemas import BookmarkedSessionResponse, EventFilters, EventPage, NotificationResponse, TicketResponse

router = APIRouter(prefix="/me", tags=["Me: saved events, bookmarks, tickets"])


@router.get("/saved-events", response_model=EventPage)
async def list_saved_events(service: MeServiceDep, filters: Annotated[EventFilters, Query()]):
    """Saved, still-published events, soonest first. `includePast=true` adds ones that already ended."""
    return await service.list_saved_events(filters)


@router.put("/saved-events/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
async def save_event(event_id: uuid.UUID, service: MeServiceDep):
    """**404** for unknown, draft and cancelled events."""
    await service.save_event(event_id)


@router.delete("/saved-events/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unsave_event(event_id: uuid.UUID, service: MeServiceDep):
    await service.unsave_event(event_id)


@router.get("/bookmarks", response_model=list[BookmarkedSessionResponse])
async def list_bookmarks(service: MeServiceDep):
    return await service.list_bookmarks()


@router.put("/bookmarks/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def bookmark_session(session_id: uuid.UUID, service: MeServiceDep):
    """**404** unless the session belongs to a published event."""
    await service.bookmark_session(session_id)


@router.delete("/bookmarks/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unbookmark_session(session_id: uuid.UUID, service: MeServiceDep):
    await service.unbookmark_session(session_id)


# ------------------------------------------------------------- tickets (Phase 5)


@router.get("/tickets", response_model=list[TicketResponse])
async def list_my_tickets(service: BookingServiceDep, when: Literal["upcoming", "past"] = "upcoming"):
    """The Tickets screen's two tabs. Cancelled tickets are included (status CANCELLED)."""
    return await service.list_tickets(upcoming=when == "upcoming")


@router.get("/tickets/{ticket_id}", response_model=TicketResponse)
async def get_my_ticket(ticket_id: uuid.UUID, service: BookingServiceDep):
    return await service.get_ticket(ticket_id)


@router.post("/tickets/{ticket_id}/cancel", response_model=TicketResponse)
async def cancel_my_ticket(ticket_id: uuid.UUID, service: BookingServiceDep):
    """
    Cancel before the event starts; the seat goes back on sale. Cancelling an
    already-cancelled ticket returns it unchanged (safe to retry).
    **409** checked in, or `REGISTRATION_CLOSED` once the event has started.
    """
    return await service.cancel_ticket(ticket_id)


# ------------------------------------------------------- notifications (Phase 6)


@router.get("/notifications", response_model=list[NotificationResponse])
async def list_my_notifications(service: MeServiceDep, limit: int = Query(default=50, ge=1, le=200)):
    """Notifications that were SENT to me (confirmations, reminders, cancellations), newest first."""
    return await service.list_notifications(limit)
