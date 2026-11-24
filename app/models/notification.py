"""
The `notifications` table (Phase 6): the OUTBOX, and later the user's inbox.

THE PROBLEM THE OUTBOX SOLVES
-----------------------------
"Book the seat AND send a push notification." Two systems: our database and
the push service. There's no transaction that covers both:
  - send first, then commit  -> the commit fails: a push for a booking that doesn't exist
  - commit first, then send  -> the process dies in between: a booking with no push, forever
  - send inside the transaction -> the request waits on someone else's server
    while holding a database connection and the seat's row lock (Phase 1's
    lesson: never hold a connection while waiting on something else)

THE OUTBOX PATTERN
------------------
Don't send anything in the request. INSERT a row here, "this user should be
told X", in the SAME transaction as the booking. Then both exist, or neither
does. A separate WORKER reads pending rows, sends them, and marks them SENT,
retrying failures with a backoff.

Delivery is AT LEAST ONCE: if the worker crashes after the push service
accepted a message but before marking it SENT, it will send it again. So
every push carries the notification's id as an idempotency key (Phase 5's
idea, now on the other side), and the provider ignores repeats.

WHAT'S STORED: WHAT HAPPENED, NOT THE TEXT
The row says kind + ids ("EVENT_REMINDER for ticket X"). The worker renders
the title and text when it sends, from the data as it is THEN, and first
checks the notification is still true (a reminder for a cancelled ticket
is SKIPPED, not sent). The text actually sent is saved for the inbox.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import NotificationKind, NotificationStatus


class Notification(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "notifications"

    __table_args__ = (
        # The worker's question, every few seconds: "which PENDING rows are due?"
        # A partial index on exactly those rows: SENT ones (the vast majority,
        # eventually) never enter it, so it stays small.
        Index("ix_notifications_pending_due_at", "due_at", postgresql_where=text("status = 'PENDING'")),
        # The inbox: GET /me/notifications, newest first.
        Index("ix_notifications_user_id_created_at", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[NotificationKind] = mapped_column(Enum(NotificationKind, name="notification_kind"))
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    ticket_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"))

    # "reminder:<ticket id>", "cancelled:<event id>:<user id>": the same
    # notification can never be queued twice (INSERT ... ON CONFLICT DO NOTHING).
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)

    status: Mapped[NotificationStatus] = mapped_column(
        Enum(NotificationStatus, name="notification_status"),
        default=NotificationStatus.PENDING,
        server_default=NotificationStatus.PENDING.value,
    )
    # When to send. "Now" for confirmations; 60 minutes before the start for reminders;
    # pushed later after a failed attempt (backoff).
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # A LEASE: while SENDING, the row belongs to one worker until this moment.
    # If that worker dies, the lease runs out and another worker takes the row over.
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)

    # Filled in when SENT (what the user actually saw), for the inbox.
    title: Mapped[str | None] = mapped_column(String(200))
    body: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
