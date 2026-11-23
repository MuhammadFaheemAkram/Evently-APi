"""
Event endpoints (all under /api/v1), public and read-only in Phase 1:

    GET /events                    upcoming published events (filters + paging)
    GET /events/{id}               one event: organizer, ticket types, seats left
    GET /events/{id}/sessions      the agenda

ASYNC: every endpoint is `async def`, so FastAPI calls it directly ON the
event loop. No worker thread, unlike SpendWise's `def` endpoints. That's
only safe because everything inside awaits non-blocking calls (asyncpg).
One blocking call here (time.sleep, requests.get, a sync driver) would
freeze EVERY request on the server: see the /lab endpoints.

No login needed: Discover works before the user signs in.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import EventServiceDep
from app.schemas import EventDetailResponse, EventFilters, EventPage, ScheduleSessionResponse

router = APIRouter(prefix="/events", tags=["Events"])


@router.get("", response_model=EventPage)
async def list_events(service: EventServiceDep, filters: Annotated[EventFilters, Query()]):
    """
    Upcoming **published** events, soonest first.

    Filters: `category`, `city` (case-insensitive), `featured`, `from` / `to`
    (start time, ISO 8601 **with** a time zone), `includePast`, `limit` (1-100), `offset`.
    """
    return await service.list_events(filters)


@router.get("/{event_id}", response_model=EventDetailResponse)
async def get_event(event_id: uuid.UUID, service: EventServiceDep):
    """One published event. **404** for unknown, draft and cancelled events."""
    return await service.get_event(event_id)


@router.get("/{event_id}/sessions", response_model=list[ScheduleSessionResponse])
async def list_sessions(event_id: uuid.UUID, service: EventServiceDep):
    """The event's agenda in time order."""
    return await service.list_sessions(event_id)
