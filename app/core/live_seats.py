"""
LIVE SEATS (Phase 7): "12 seats left" updating on everyone's screen, as it happens.

THREE WAYS TO KEEP A SCREEN UP TO DATE
  - POLLING: every phone asks GET /events/{id} every few seconds. Simple, but
    1,000 viewers x 1 request/s = 1,000 requests/s, mostly answering "nothing changed".
  - WEBSOCKETS: a two-way connection. Great for chat; more than "seats left" needs.
  - SERVER-SENT EVENTS (what we use): one long HTTP response the server keeps
    writing to. One-way (server -> phone), plain HTTP, and browsers reconnect
    automatically. On Android: OkHttp's okhttp-sse (EventSource).

HOW A BOOKING REACHES 1,000 SCREENS

    booking transaction ... SELECT pg_notify('seats_changed', '<event id>') ... COMMIT
          │  PostgreSQL delivers the notification only AFTER COMMIT (a rolled-back
          │  booking never announces anything) and to EVERY listening connection,
          │  i.e. every API process
          ▼
    LiveSeatsHub (one per process, one dedicated asyncpg connection doing LISTEN)
          │  loads the event's seats ONCE: one query per change, not one per viewer
          ▼
    each viewer's asyncio.Queue (size 1: only the LATEST snapshot matters)
          ▼
    each viewer's SSE stream:  event: seats  /  data: {"seatsLeft": 12, ...}

  - A burst of 100 bookings doesn't mean 100 x 1,000 messages: while a load
    is running, further NOTIFYs only mark the event "dirty", and ONE more load
    follows ("coalescing"). A slow phone simply gets the newest snapshot.
  - No database connection is held by any viewer. 1,000 open streams cost
    1,000 small Queues, not 1,000 of our 20 pool connections.

KNOWN LIMIT: if the LISTEN connection drops, notifications sent meanwhile are
lost (PostgreSQL doesn't queue them for absent listeners). A production hub
would reconnect and re-send snapshots to everyone. The ~15 s keep-alive
comment at least shows the phone the stream is still open.
"""

import asyncio
import logging
import uuid
from typing import Any

import asyncpg
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Event, EventStatus, TicketType

logger = logging.getLogger(__name__)

CHANNEL = "seats_changed"


async def notify_seats_changed(db: AsyncSession, event_id: uuid.UUID) -> None:
    """
    Call INSIDE the transaction that changed seats. PostgreSQL holds the
    notification until COMMIT (and drops it on ROLLBACK): the announcement
    is exactly as reliable as the change itself.
    """
    await db.execute(select(func.pg_notify(CHANNEL, str(event_id))))


async def load_snapshot(session_factory: async_sessionmaker[AsyncSession], event_id: uuid.UUID) -> dict[str, Any] | None:
    """The live numbers for one PUBLISHED event; None if it isn't (any more). A SHORT session."""
    async with session_factory() as db:
        status = await db.scalar(select(Event.status).where(Event.id == event_id))
        if status != EventStatus.PUBLISHED:
            return None
        rows = (
            await db.execute(
                select(TicketType.id, TicketType.kind, TicketType.capacity, TicketType.sold)
                .where(TicketType.event_id == event_id)
                .order_by(TicketType.price, TicketType.id)
            )
        ).all()
    ticket_types = []
    seats_left = 0
    attendees = 0
    for ticket_type_id, kind, capacity, sold in rows:
        ticket_types.append({"id": str(ticket_type_id), "kind": kind.value, "seatsLeft": capacity - sold})
        seats_left += capacity - sold
        attendees += sold
    return {"eventId": str(event_id), "seatsLeft": seats_left, "attendeeCount": attendees, "ticketTypes": ticket_types}


class LiveSeatsHub:
    """One per API process. Started and stopped in the app's lifespan (app/main.py)."""

    def __init__(self, database_url: str, session_factory: async_sessionmaker[AsyncSession]):
        # asyncpg itself doesn't know SQLAlchemy's "+asyncpg" dialect marker.
        self.dsn = database_url.replace("postgresql+asyncpg://", "postgresql://")
        self.session_factory = session_factory
        self.connection: asyncpg.Connection | None = None
        self.subscribers: dict[uuid.UUID, set[asyncio.Queue]] = {}
        self.loading: set[uuid.UUID] = set()
        self.dirty: set[uuid.UUID] = set()
        self.tasks: set[asyncio.Task] = set()  # strong references (asyncio keeps only weak ones)
        # Counters for the lab endpoint and the tests.
        self.notifications_received = 0
        self.snapshot_loads = 0

    async def start(self) -> None:
        # A DEDICATED connection, outside the pool: LISTEN only works on the
        # connection that issued it, and it must stay open for the process's life.
        self.connection = await asyncpg.connect(self.dsn)
        await self.connection.add_listener(CHANNEL, self._on_notification)
        logger.info("Live seats: listening on '%s'.", CHANNEL)

    async def stop(self) -> None:
        if self.connection is not None:
            await self.connection.remove_listener(CHANNEL, self._on_notification)
            await self.connection.close()
            self.connection = None
        for task in list(self.tasks):
            task.cancel()

    # ---------------------------------------------------------- subscribers

    def subscribe(self, event_id: uuid.UUID) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        self.subscribers.setdefault(event_id, set()).add(queue)
        return queue

    def unsubscribe(self, event_id: uuid.UUID, queue: asyncio.Queue) -> None:
        viewers = self.subscribers.get(event_id)
        if viewers is not None:
            viewers.discard(queue)
            if not viewers:
                del self.subscribers[event_id]

    def viewer_count(self) -> int:
        total = 0
        for viewers in self.subscribers.values():
            total += len(viewers)
        return total

    # ------------------------------------------------------- notifications

    def _on_notification(self, connection, pid, channel, payload) -> None:
        """
        asyncpg calls this ON THE EVENT LOOP for every NOTIFY. It must not
        block, so it only starts (or marks for) a refresh.
        """
        self.notifications_received += 1
        try:
            event_id = uuid.UUID(payload)
        except ValueError:
            return
        if event_id not in self.subscribers:
            return  # nobody is watching this event in THIS process
        if event_id in self.loading:
            self.dirty.add(event_id)  # coalesce: one more load after the current one
            return
        self.loading.add(event_id)
        task = asyncio.create_task(self._refresh(event_id))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _refresh(self, event_id: uuid.UUID) -> None:
        try:
            while True:
                self.dirty.discard(event_id)
                snapshot = await load_snapshot(self.session_factory, event_id)
                self.snapshot_loads += 1
                self.publish(event_id, snapshot)
                if event_id not in self.dirty:
                    break
        except Exception:
            logger.exception("Live seats: refreshing event %s failed.", event_id)
        finally:
            self.loading.discard(event_id)

    def publish(self, event_id: uuid.UUID, snapshot: dict[str, Any] | None) -> None:
        """Give every viewer the newest snapshot, REPLACING one they haven't read yet."""
        for queue in self.subscribers.get(event_id, set()):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(snapshot)
