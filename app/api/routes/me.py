"""
The logged-in user's personal lists (under /api/v1), Phase 4. Any role.

    GET    /me/saved-events               my saved events (same filters + cursor as /events)
    PUT    /me/saved-events/{eventId}     save     -> 204  (again: still 204)
    DELETE /me/saved-events/{eventId}     unsave   -> 204  (not saved: still 204)
    GET    /me/bookmarks                  my bookmarked sessions across events, in time order
    PUT    /me/bookmarks/{sessionId}      bookmark -> 204
    DELETE /me/bookmarks/{sessionId}      remove   -> 204

WHY PUT AND DELETE, NOT POST
"Saved" is a yes/no STATE of (me, event). PUT means "make it so", and doing it
twice leaves the same state: IDEMPOTENT. A POST would mean "create another
one", and a retry after a timeout would raise the question "did the first
one work?". With PUT the app simply retries. (Android: a heart button that
can be tapped twice, or retried by WorkManager, without breaking anything.)
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.api.deps import MeServiceDep
from app.schemas import BookmarkedSessionResponse, EventFilters, EventPage

router = APIRouter(prefix="/me", tags=["Me: saved events and bookmarks"])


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
