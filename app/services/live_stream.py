"""
The SSE stream for GET /events/{id}/live (Phase 7).

SERVER-SENT EVENTS FORMAT: plain text over one long HTTP response
(Content-Type: text/event-stream). Each message ends with a blank line:

    retry: 3000                     <- "if the connection drops, reconnect after 3 s"

    event: seats
    data: {"seatsLeft": 44, "attendeeCount": 96, ...}

    : keep-alive                    <- a COMMENT (starts with ":"): ignored by clients,
                                       but it keeps proxies from closing an idle
                                       connection, and shows us when a client is gone

    event: closed
    data: {"reason": "The event is no longer available."}

AN ASYNC GENERATOR: `async def` + `yield`. StreamingResponse pulls the next
piece whenever the previous one has been sent. Between pieces the generator is
suspended at an `await` (waiting on its Queue), costing no thread and no
database connection. When the phone disconnects, Starlette cancels it, and the
`finally` unsubscribes it from the hub.
(Kotlin: a `flow { emit(...) }` collected by the HTTP layer.)
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.live_seats import LiveSeatsHub, load_snapshot


def sse_message(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


async def seat_events(
    hub: LiveSeatsHub,
    session_factory: async_sessionmaker[AsyncSession],
    event_id: uuid.UUID,
    is_disconnected: Callable[[], Awaitable[bool]],
    heartbeat_seconds: float = 15.0,
) -> AsyncIterator[str]:
    # Subscribe BEFORE reading the first snapshot: a change committed in
    # between is then in our Queue, not lost in the gap.
    queue = hub.subscribe(event_id)
    try:
        yield "retry: 3000\n\n"
        snapshot = await load_snapshot(session_factory, event_id)
        if snapshot is None:
            yield sse_message("closed", {"reason": "The event is no longer available."})
            return
        yield sse_message("seats", snapshot)
        last_sent = snapshot

        while True:
            if await is_disconnected():
                return
            try:
                async with asyncio.timeout(heartbeat_seconds):
                    snapshot = await queue.get()  # suspended here, for free, until a change
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if snapshot is None:
                # Cancelled or unpublished while we watched.
                yield sse_message("closed", {"reason": "The event is no longer available."})
                return
            if snapshot != last_sent:
                yield sse_message("seats", snapshot)
                last_sent = snapshot
    finally:
        hub.unsubscribe(event_id, queue)
