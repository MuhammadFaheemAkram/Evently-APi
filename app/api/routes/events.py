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
PHASE 4: OPTIONAL login. With a valid token, events carry `isSaved` and
sessions carry `isBookmarked` for that user; without one, both are false.
(A bad token is still a 401, see get_optional_user.)

CACHING NOTE: a response now depends on WHO asks, so a shared HTTP cache
(a CDN) must never serve one user's answer to another. A real deployment sends
`Cache-Control: private` or `Vary: Authorization` on these endpoints.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Query, status
from fastapi.responses import JSONResponse

from app.api.deps import BookingServiceDep, EventServiceDep
from app.schemas import EventDetailResponse, EventFilters, EventPage, RsvpCreate, ScheduleSessionResponse, TicketResponse

# A client-chosen id for one booking attempt (a UUID). Letters, digits, - and _ only.
IdempotencyKeyHeader = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=100,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="Send a new UUID per booking, and the SAME one when retrying it.",
    ),
]

router = APIRouter(prefix="/events", tags=["Events"])


@router.get("", response_model=EventPage)
async def list_events(service: EventServiceDep, filters: Annotated[EventFilters, Query()]):
    """
    Upcoming **published** events, soonest first.

    - `q`: full-text search over title, description, venue, city and organizer
      (stemmed: "workshops" finds "Workshop"; `"exact phrase"`, `-exclude`, `or`)
    - filters: `category`, `city`, `featured`, `price` (FREE/PAID), `location`
      (ONLINE/OFFLINE/HYBRID), `from` / `to` (ISO 8601 **with** a time zone), `includePast`
    - paging: `limit` (1-100) and `cursor` = the `nextCursor` of the previous page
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


@router.post(
    "/{event_id}/rsvp",
    response_model=TicketResponse,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "SOLD_OUT, ALREADY_REGISTERED or REGISTRATION_CLOSED"}},
)
async def rsvp(
    event_id: uuid.UUID,
    body: RsvpCreate,
    service: BookingServiceDep,
    idempotency_key: IdempotencyKeyHeader = None,
):
    """
    PHASE 5: book a seat (login required). Returns the ticket, with its QR `code`.

    **Idempotency-Key** (header, recommended): if the app retries with the same
    key, it gets the SAME 201 response back (header `Idempotent-Replayed: true`)
    instead of a second booking. The same key with a different body is a 422.

    **409** with `code`: `SOLD_OUT` · `ALREADY_REGISTERED` · `REGISTRATION_CLOSED`.
    """
    outcome = await service.rsvp(event_id, body, idempotency_key)
    if outcome.replayed_body is not None:
        # The stored JSON exactly as first sent, not rebuilt from today's data:
        # a replay must be indistinguishable from the original answer.
        return JSONResponse(
            status_code=outcome.replayed_status,
            content=outcome.replayed_body,
            headers={"Idempotent-Replayed": "true"},
        )
    return outcome.ticket
