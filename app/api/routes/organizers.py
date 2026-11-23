"""
Organizer endpoints (under /api/v1), public and read-only in Phase 1:

    GET /organizers/{id}           profile + number of upcoming events
    GET /organizers/{id}/events    their upcoming published events (same filters as /events)
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import EventServiceDep
from app.schemas import EventFilters, EventPage, OrganizerResponse

router = APIRouter(prefix="/organizers", tags=["Organizers"])


@router.get("/{organizer_id}", response_model=OrganizerResponse)
async def get_organizer(organizer_id: uuid.UUID, service: EventServiceDep):
    return await service.get_organizer(organizer_id)


@router.get("/{organizer_id}/events", response_model=EventPage)
async def list_organizer_events(
    organizer_id: uuid.UUID,
    service: EventServiceDep,
    filters: Annotated[EventFilters, Query()],
):
    return await service.list_organizer_events(organizer_id, filters)
