"""
NotificationRepository (Phase 6): the outbox's queries.

Two kinds of callers:
  - REQUEST code (booking, cancelling an event) only ENQUEUES rows, inside
    its own transaction. Cheap, no network.
  - The WORKER claims due rows, then records what happened to each.

THE CLAIM: a job queue in PostgreSQL (SpendWise Phase 6's SKIP LOCKED, plus a lease)

    UPDATE notifications
       SET status = 'SENDING', locked_until = now() + <lease>, attempts = attempts + 1
     WHERE id IN (SELECT id FROM notifications
                   WHERE (status = 'PENDING' AND due_at <= now())
                      OR (status = 'SENDING' AND locked_until < now())     -- a dead worker's rows
                   ORDER BY due_at
                   LIMIT 50
                   FOR UPDATE SKIP LOCKED)
    RETURNING id

  - FOR UPDATE SKIP LOCKED: two workers running this at the same moment
    get DIFFERENT rows: each skips rows the other has locked, instead of
    waiting for them or taking them too.
  - The claim is COMMITTED at once. Sending happens AFTER, with no
    transaction open and no connection held (it can take seconds).
  - The LEASE (locked_until): SENDING is only valid until then. If the
    worker crashes mid-send, the rows come back by themselves when the
    lease runs out. No row can be lost or stuck forever.
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Event,
    Notification,
    NotificationKind,
    NotificationStatus,
    Ticket,
    TicketStatus,
    User,
)


class NotificationRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ------------------------------------------------------------- enqueue

    async def enqueue(
        self,
        user_id: uuid.UUID,
        kind: NotificationKind,
        event_id: uuid.UUID,
        ticket_id: uuid.UUID | None,
        dedupe_key: str,
        due_at: datetime,
    ) -> None:
        """Queue one notification; a second one with the same dedupe_key is ignored."""
        statement = (
            insert(Notification)
            .values(
                id=uuid.uuid4(),
                user_id=user_id,
                kind=kind,
                event_id=event_id,
                ticket_id=ticket_id,
                dedupe_key=dedupe_key,
                due_at=due_at,
            )
            .on_conflict_do_nothing(index_elements=["dedupe_key"])
        )
        await self.db.execute(statement)

    async def enqueue_event_cancelled(self, event_id: uuid.UUID) -> None:
        """
        "Event cancelled" for EVERY active ticket holder, in ONE statement:

            INSERT INTO notifications (...) SELECT ... FROM tickets WHERE event_id = ? AND active

        5 or 5,000 ticket holders: one round trip, inside the cancel transaction.
        (A Python loop of 5,000 INSERTs would hold the event's lock much longer.)
        """
        rows = select(
            func.gen_random_uuid(),
            Ticket.user_id,
            literal(NotificationKind.EVENT_CANCELLED.value).cast(Notification.kind.type),
            Ticket.event_id,
            Ticket.id,
            func.concat("cancelled:", Ticket.event_id, ":", Ticket.user_id),
            func.now(),
        ).where(
            Ticket.event_id == event_id,
            Ticket.status.in_((TicketStatus.REGISTERED, TicketStatus.CHECKED_IN)),
        )
        statement = (
            insert(Notification)
            .from_select(["id", "user_id", "kind", "event_id", "ticket_id", "dedupe_key", "due_at"], rows)
            .on_conflict_do_nothing(index_elements=["dedupe_key"])
        )
        await self.db.execute(statement)

    # -------------------------------------------------------------- worker

    async def claim_due(self, batch_size: int, lease: timedelta) -> list[uuid.UUID]:
        """See the module note. Returns the ids now owned by this worker until the lease ends."""
        claimable = (
            select(Notification.id)
            .where(
                or_(
                    (Notification.status == NotificationStatus.PENDING) & (Notification.due_at <= func.now()),
                    (Notification.status == NotificationStatus.SENDING) & (Notification.locked_until < func.now()),
                )
            )
            .order_by(Notification.due_at)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        statement = (
            update(Notification)
            .where(Notification.id.in_(claimable.scalar_subquery()))
            .values(
                status=NotificationStatus.SENDING,
                locked_until=func.now() + lease,
                attempts=Notification.attempts + 1,
            )
            .returning(Notification.id)
            .execution_options(synchronize_session=False)
        )
        return list((await self.db.scalars(statement)).all())

    async def load_claimed(
        self, ids: list[uuid.UUID]
    ) -> list[tuple[Notification, Event, Ticket | None, User]]:
        """Each claimed notification with its event, ticket and user (for the time zone), in ONE query."""
        if not ids:
            return []
        statement = (
            select(Notification, Event, Ticket, User)
            .join(Event, Event.id == Notification.event_id)
            .join(User, User.id == Notification.user_id)
            .outerjoin(Ticket, Ticket.id == Notification.ticket_id)
            .where(Notification.id.in_(ids))
            .order_by(Notification.due_at)
        )
        rows = (await self.db.execute(statement)).all()
        results = []
        for notification, event, ticket, user in rows:
            results.append((notification, event, ticket, user))
        return results

    async def mark_sent(self, notification_id: uuid.UUID, title: str, body: str, now: datetime) -> None:
        await self._set(
            notification_id,
            status=NotificationStatus.SENT,
            title=title,
            body=body,
            sent_at=now,
            locked_until=None,
            last_error=None,
        )

    async def mark_skipped(self, notification_id: uuid.UUID, reason: str) -> None:
        await self._set(notification_id, status=NotificationStatus.SKIPPED, last_error=reason, locked_until=None)

    async def mark_retry(self, notification_id: uuid.UUID, error: str, next_due_at: datetime) -> None:
        await self._set(
            notification_id,
            status=NotificationStatus.PENDING,
            due_at=next_due_at,
            last_error=error,
            locked_until=None,
        )

    async def mark_failed(self, notification_id: uuid.UUID, error: str) -> None:
        await self._set(notification_id, status=NotificationStatus.FAILED, last_error=error, locked_until=None)

    async def _set(self, notification_id: uuid.UUID, **values) -> None:
        # Only while WE still hold it (status SENDING). If our lease ran out and
        # another worker took the row over, our late result must not overwrite theirs.
        statement = (
            update(Notification)
            .where(Notification.id == notification_id, Notification.status == NotificationStatus.SENDING)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        await self.db.execute(statement)

    # --------------------------------------------------------------- inbox

    async def list_sent_for_user(self, user_id: uuid.UUID, limit: int) -> list[Notification]:
        statement = (
            select(Notification)
            .where(Notification.user_id == user_id, Notification.status == NotificationStatus.SENT)
            .order_by(Notification.sent_at.desc(), Notification.id)
            .limit(limit)
        )
        return list((await self.db.scalars(statement)).all())
