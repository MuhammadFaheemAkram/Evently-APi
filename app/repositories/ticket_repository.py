"""
TicketRepository (Phase 5): seats, tickets and idempotency keys.

THE ONE QUERY THAT STOPS OVERSELLING
------------------------------------
    UPDATE ticket_types SET sold = sold + 1
    WHERE id = :id AND sold < capacity
    RETURNING id

Checking ("is there a seat?") and taking ("sold + 1") happen in ONE
statement, which PostgreSQL runs atomically on that row:
  - 100 requests for the last seat: PostgreSQL lets them update the row ONE
    AT A TIME (the first locks the row until its transaction ends). Each one
    re-checks `sold < capacity` against the row as it is NOW, not as it was
    when the request began. Exactly one gets a row back; 99 get nothing -> SOLD_OUT.
  - No separate SELECT first, so no window between "I saw a free seat" and
    "I took it" (the classic "check, then act" race from Phase 3).
  - `sold = sold + 1` is computed IN the database. Python's "read 9, write 10"
    would let two requests both write 10: a LOST UPDATE (two tickets, one seat
    counted). tests/test_booking_strategies.py shows both bugs happen.
And CHECK (sold <= capacity) on the table is the last line of defence.

The row stays locked until COMMIT, so keep the rest of the booking short.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Event, IdempotencyKey, Ticket, TicketStatus, TicketType

ACTIVE_STATUSES = (TicketStatus.REGISTERED, TicketStatus.CHECKED_IN)


class TicketRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ---------------------------------------------------------------- seats

    async def claim_seat(self, ticket_type_id: uuid.UUID) -> bool:
        """True = a seat was taken for us. False = sold out. (See the module note.)"""
        statement = (
            update(TicketType)
            .where(TicketType.id == ticket_type_id, TicketType.sold < TicketType.capacity)
            .values(sold=TicketType.sold + 1)
            .returning(TicketType.id)
            # The UPDATE runs in SQL; don't try to sync Python objects in the session.
            .execution_options(synchronize_session=False)
        )
        return (await self.db.scalar(statement)) is not None

    async def release_seat(self, ticket_type_id: uuid.UUID) -> None:
        """A cancelled ticket gives its seat back (CHECK sold >= 0 guards against bugs)."""
        statement = (
            update(TicketType)
            .where(TicketType.id == ticket_type_id)
            .values(sold=TicketType.sold - 1)
            .execution_options(synchronize_session=False)
        )
        await self.db.execute(statement)

    # -------------------------------------------------------------- tickets

    async def add(self, ticket: Ticket) -> Ticket:
        self.db.add(ticket)
        await self.db.flush()  # INSERT now: the partial unique index is checked HERE
        return ticket

    async def get_active(self, user_id: uuid.UUID, event_id: uuid.UUID) -> Ticket | None:
        statement = select(Ticket).where(
            Ticket.user_id == user_id,
            Ticket.event_id == event_id,
            Ticket.status.in_(ACTIVE_STATUSES),
        )
        return (await self.db.scalars(statement)).first()

    def _with_details(self):
        # selectinload, not joinedload: these queries may use FOR UPDATE, and
        # PostgreSQL refuses FOR UPDATE on the nullable side of an outer join.
        return select(Ticket).options(selectinload(Ticket.event), selectinload(Ticket.ticket_type))

    async def get_mine(self, user_id: uuid.UUID, ticket_id: uuid.UUID, lock: bool = False) -> Ticket | None:
        statement = self._with_details().where(Ticket.id == ticket_id, Ticket.user_id == user_id)
        if lock:
            statement = statement.with_for_update(of=Ticket).execution_options(populate_existing=True)
        return (await self.db.scalars(statement)).first()

    async def list_mine(self, user_id: uuid.UUID, upcoming: bool, now: datetime) -> list[Ticket]:
        """Upcoming: soonest first. Past: most recent first. Includes cancelled tickets."""
        statement = self._with_details().join(Event, Event.id == Ticket.event_id).where(Ticket.user_id == user_id)
        if upcoming:
            statement = statement.where(Event.ends_at > now).order_by(Event.starts_at, Ticket.id)
        else:
            statement = statement.where(Event.ends_at <= now).order_by(Event.starts_at.desc(), Ticket.id)
        return list((await self.db.scalars(statement)).all())

    async def rsvped_event_ids(self, user_id: uuid.UUID, event_ids: list[uuid.UUID]) -> set[uuid.UUID]:
        """isRsvped for a whole page in ONE query (like isSaved in Phase 4)."""
        if not event_ids:
            return set()
        statement = select(Ticket.event_id).where(
            Ticket.user_id == user_id,
            Ticket.event_id.in_(event_ids),
            Ticket.status.in_(ACTIVE_STATUSES),
        )
        return set((await self.db.scalars(statement)).all())

    async def get_by_code_for_organizer(self, code: str, organizer_id: uuid.UUID) -> Ticket | None:
        """The scanned ticket, but only if it's for one of THIS organizer's events. Locked."""
        statement = (
            select(Ticket)
            .join(Event, Event.id == Ticket.event_id)
            .where(Ticket.code == code, Event.organizer_id == organizer_id)
            .options(selectinload(Ticket.event), selectinload(Ticket.ticket_type), selectinload(Ticket.user))
            .with_for_update(of=Ticket)
            .execution_options(populate_existing=True)
        )
        return (await self.db.scalars(statement)).first()

    async def list_for_event(self, event_id: uuid.UUID) -> list[Ticket]:
        statement = (
            select(Ticket)
            .where(Ticket.event_id == event_id)
            .options(selectinload(Ticket.user), selectinload(Ticket.ticket_type))
            .order_by(Ticket.created_at, Ticket.id)
        )
        return list((await self.db.scalars(statement)).all())

    # ---------------------------------------------------- idempotency keys

    async def claim_idempotency_key(self, user_id: uuid.UUID, key: str, request_hash: str) -> bool:
        """
        Try to be the FIRST request with this key. True = go ahead and do the work.
        False = another request already used it.

        If that other request is still RUNNING (not committed), this INSERT
        WAITS for it: PostgreSQL can't decide the conflict until the other
        transaction commits or rolls back. Then:
          - it committed   -> conflict -> False -> we replay its stored response
          - it rolled back -> no conflict -> True -> we do the work ourselves
        So two simultaneous retries can never both book.
        """
        statement = (
            insert(IdempotencyKey)
            .values(user_id=user_id, key=key, request_hash=request_hash)
            .on_conflict_do_nothing()
            .returning(IdempotencyKey.key)
        )
        return (await self.db.scalar(statement)) is not None

    async def get_idempotency_key(self, user_id: uuid.UUID, key: str) -> IdempotencyKey | None:
        return await self.db.get(IdempotencyKey, (user_id, key))

    async def store_response(self, user_id: uuid.UUID, key: str, status_code: int, body: dict[str, Any]) -> None:
        statement = (
            update(IdempotencyKey)
            .where(IdempotencyKey.user_id == user_id, IdempotencyKey.key == key)
            .values(response_status=status_code, response_body=body)
        )
        await self.db.execute(statement)
