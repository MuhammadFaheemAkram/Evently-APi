"""
Phase 5: TICKETS (an RSVP) and IDEMPOTENCY KEYS.

    user ──< ticket >── ticket_type ──> event

A ticket is a RECORD of something that happened: nothing deletes it. Cancelling
sets status CANCELLED and gives the seat back. So every foreign key here is the
default NO ACTION: PostgreSQL refuses to delete an event, ticket type or user
that still has tickets (and the API never tries).

ONE ACTIVE TICKET PER USER PER EVENT: a PARTIAL UNIQUE INDEX

    CREATE UNIQUE INDEX ... ON tickets (user_id, event_id) WHERE status <> 'CANCELLED'

A plain UNIQUE (user_id, event_id) would forbid booking again after cancelling.
The partial index only counts ACTIVE tickets: cancel, then book again, is fine.
It's also the final guard against a user double-tapping "RSVP" (two requests
at once): the second INSERT fails, whatever the code checked before.

THE TICKET CODE (for the QR code at the door)
A random, unguessable string (secrets.token_urlsafe). Unlike a refresh token
it's stored in PLAIN text: the app must be able to show it again at any time,
and it's only an admission pass (it can't log anyone in). It's UNIQUE, so the
door scanner finds the ticket with one indexed lookup.
"""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, DateTime, Enum, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import TicketStatus

if TYPE_CHECKING:
    from app.models.event import Event
    from app.models.ticket_type import TicketType
    from app.models.user import User


class Ticket(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "tickets"

    __table_args__ = (
        Index(
            "uq_tickets_one_active_per_user_event",
            "user_id",
            "event_id",
            unique=True,
            postgresql_where=text("status <> 'CANCELLED'"),
        ),
        # The status's timestamp must exist (as for events in Phase 3).
        CheckConstraint("status <> 'CANCELLED' OR cancelled_at IS NOT NULL", name="cancelled_has_cancelled_at"),
        CheckConstraint("status <> 'CHECKED_IN' OR checked_in_at IS NOT NULL", name="checked_in_has_checked_in_at"),
    )

    # Who, what, which seat type. event_id is stored next to ticket_type_id
    # (it could be derived) so the partial unique index can use it.
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("events.id"), index=True)
    ticket_type_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ticket_types.id"), index=True)

    status: Mapped[TicketStatus] = mapped_column(
        Enum(TicketStatus, name="ticket_status"),
        default=TicketStatus.REGISTERED,
    )
    attendee_note: Mapped[str | None] = mapped_column(String(500))
    code: Mapped[str] = mapped_column(String(64), unique=True)

    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    event: Mapped["Event"] = relationship(lazy="raise")
    ticket_type: Mapped["TicketType"] = relationship(lazy="raise")
    user: Mapped["User"] = relationship(lazy="raise")


class IdempotencyKey(Base):
    """
    "Did I already do this request?" for POST /events/{id}/rsvp (Phase 5).

    The app sends a random `Idempotency-Key` header (a UUID) with each booking,
    and the SAME key again if it has to retry (timeout, lost connection, app
    killed after sending). The first request books and stores its response
    here; every retry gets that stored response back instead of a second
    booking (or a confusing "already registered").

    (user_id, key) is the primary key: keys only need to be unique per user,
    and one user can never replay another user's key.
    """

    __tablename__ = "idempotency_keys"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    # SHA-256 of what was asked: the same key with a DIFFERENT request is a client bug (422).
    request_hash: Mapped[str] = mapped_column(String(64))
    # Filled in when the request succeeded (in the same transaction as the booking).
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
