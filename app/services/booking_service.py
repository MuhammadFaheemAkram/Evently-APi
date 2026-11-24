"""
BookingService (Phase 5): a logged-in user books, views and cancels tickets.

ONE RSVP = ONE TRANSACTION. Every step below happens inside the transaction
that get_db() opened for this request. If ANY step fails, nothing is kept:
no seat taken, no ticket, no idempotency key.

    0. Idempotency-Key header?  claim it (or replay the stored response)
    1. the event: published (else 404), not started (else REGISTRATION_CLOSED)
    2. the ticket type belongs to this event (else 422)
    3. no active ticket yet (else ALREADY_REGISTERED): a friendly early check
    4. claim_seat: the atomic UPDATE ... WHERE sold < capacity (else SOLD_OUT).
       It LOCKS this ticket type's row until COMMIT: bookings of one ticket
       type go through here one at a time (Phase 7 measured the consequences)
    5. INSERT the ticket: the partial unique index is the real guard against
       a double booking that slipped past step 3 (two taps at once)
    6. Phase 6: queue the notifications (OUTBOX rows, no network here):
       "RSVP confirmed" now, and a reminder before the event starts
    7. store the response under the idempotency key
    8. COMMIT: the seat, the ticket, the notifications and the key become real together

Payment is out of scope: a "paid" ticket is a reservation at that price.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    AlreadyRegisteredError,
    BusinessRuleError,
    ConflictError,
    NotFoundError,
    RegistrationClosedError,
    SoldOutError,
)
from app.core.live_seats import notify_seats_changed
from app.core.rate_limit import RateLimiter, rsvp_limit
from app.models import EventStatus, NotificationKind, Ticket, TicketStatus, User
from app.repositories import EventRepository, NotificationRepository, TicketRepository
from app.schemas import RsvpCreate, TicketEventInfo, TicketResponse, TicketTypeInfo


def to_ticket_response(ticket: Ticket) -> TicketResponse:
    """Needs ticket.event and ticket.ticket_type loaded (lazy="raise" otherwise)."""
    event = ticket.event
    is_active = ticket.status in (TicketStatus.REGISTERED, TicketStatus.CHECKED_IN)
    show_link = is_active and event.status == EventStatus.PUBLISHED
    return TicketResponse(
        id=ticket.id,
        code=ticket.code,
        status=ticket.status,
        attendee_note=ticket.attendee_note,
        created_at=ticket.created_at,
        cancelled_at=ticket.cancelled_at,
        checked_in_at=ticket.checked_in_at,
        event=TicketEventInfo.model_validate(event),
        ticket_type=TicketTypeInfo.model_validate(ticket.ticket_type),
        meeting_url=event.meeting_url if show_link else None,
    )


def request_fingerprint(event_id: uuid.UUID, data: RsvpCreate) -> str:
    """What was asked, as a hash: the same key must always mean the same request."""
    text = f"{event_id}|{data.ticket_type_id}|{data.attendee_note or ''}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class RsvpOutcome:
    """Either a NEW ticket, or the stored response of an earlier identical request."""

    ticket: TicketResponse | None = None
    replayed_status: int | None = None
    replayed_body: dict[str, Any] | None = None


class BookingService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user
        self.events = EventRepository(db)
        self.tickets = TicketRepository(db)
        self.notifications = NotificationRepository(db)

    async def rsvp(self, event_id: uuid.UUID, data: RsvpCreate, idempotency_key: str | None) -> RsvpOutcome:
        # Phase 7: at most N booking attempts per minute per user. Counted and
        # COMMITTED first: the booking's own transaction starts after this.
        await RateLimiter(self.db).hit(rsvp_limit(), str(self.user.id))

        # 0. Idempotency: have we seen this exact request before?
        if idempotency_key is not None:
            fingerprint = request_fingerprint(event_id, data)
            is_first = await self.tickets.claim_idempotency_key(self.user.id, idempotency_key, fingerprint)
            if not is_first:
                stored = await self.tickets.get_idempotency_key(self.user.id, idempotency_key)
                if stored is None or stored.response_body is None:
                    # Only possible if the first request failed in an unusual way; let the client retry.
                    raise ConflictError("A request with this Idempotency-Key is being processed. Retry shortly.")
                if stored.request_hash != fingerprint:
                    raise BusinessRuleError("This Idempotency-Key was already used for a different request.")
                return RsvpOutcome(replayed_status=stored.response_status, replayed_body=stored.response_body)

        # 1. The event.
        now = datetime.now(UTC)
        event = await self.events.get_published(event_id)
        if event is None:
            raise NotFoundError(f"Event {event_id} was not found.")
        if event.starts_at <= now:
            raise RegistrationClosedError("Registration is closed: this event has already started.")

        # 2. The ticket type must belong to THIS event (ticket_types are loaded with it).
        ticket_type = None
        for candidate in event.ticket_types:
            if candidate.id == data.ticket_type_id:
                ticket_type = candidate
        if ticket_type is None:
            raise BusinessRuleError("This ticket type doesn't belong to this event.")

        # 3. A friendly early answer for the common case (the index in step 5 is the real guard).
        if await self.tickets.get_active(self.user.id, event.id) is not None:
            raise AlreadyRegisteredError("You already have a ticket for this event.")

        # 4. Take a seat, atomically.
        #    PHASE 7 EXPERIMENT (docs/PHASE_7_SUMMARY.md): moving this to just before
        #    COMMIT, to hold the hot row's lock for less time, helped one worker
        #    (187 -> 220 bookings/s) but not four (177-191 -> 140-190 across runs).
        #    pg_stat_activity showed why: the ticket INSERTs' foreign-key checks
        #    take a SHARE lock on this same ticket type row, so dozens of waiting
        #    transactions shared-locked the hot row (MultiXact / BufferContent
        #    waits). Seat first keeps the waiting a plain queue (Lock:transactionid).
        if not await self.tickets.claim_seat(ticket_type.id):
            raise SoldOutError(f"{ticket_type.kind} tickets are sold out.")

        # 5. The ticket itself.
        ticket = Ticket(
            user_id=self.user.id,
            event_id=event.id,
            ticket_type_id=ticket_type.id,
            status=TicketStatus.REGISTERED,
            attendee_note=data.attendee_note,
            code=secrets.token_urlsafe(16),  # 128 random bits: unguessable
        )
        try:
            await self.tickets.add(ticket)
        except IntegrityError:
            # Two requests from this user at the same moment both passed step 3;
            # the partial unique index refused the second INSERT. Roll back
            # everything this request did, including the seat from step 4.
            await self.db.rollback()
            raise AlreadyRegisteredError("You already have a ticket for this event.")
        ticket.event = event
        ticket.ticket_type = ticket_type
        response = to_ticket_response(ticket)

        # 6. Phase 6: the outbox. Rows, not pushes: the worker sends them after COMMIT.
        await self.notifications.enqueue(
            self.user.id, NotificationKind.RSVP_CONFIRMED, event.id, ticket.id, f"confirmed:{ticket.id}", now
        )
        # Phase 7: the USER's lead time (GET/PATCH /settings), not one value for everyone.
        remind_at = event.starts_at - timedelta(minutes=self.user.reminder_minutes_before)
        if remind_at > now:  # booked after the reminder time: no reminder needed
            await self.notifications.enqueue(
                self.user.id, NotificationKind.EVENT_REMINDER, event.id, ticket.id, f"reminder:{ticket.id}", remind_at
            )

        # 7. Remember the answer for retries, in the same transaction.
        if idempotency_key is not None:
            body = response.model_dump(mode="json", by_alias=True)
            await self.tickets.store_response(self.user.id, idempotency_key, 201, body)

        # Phase 7: announce the new seat count to live viewers. Delivered by
        # PostgreSQL only if the COMMIT below succeeds.
        await notify_seats_changed(self.db, event.id)

        # 8. Seat + ticket + notifications + key, all or nothing.
        await self.db.commit()
        return RsvpOutcome(ticket=response)

    async def list_tickets(self, upcoming: bool) -> list[TicketResponse]:
        tickets = await self.tickets.list_mine(self.user.id, upcoming, datetime.now(UTC))
        results = []
        for ticket in tickets:
            results.append(to_ticket_response(ticket))
        return results

    async def get_ticket(self, ticket_id: uuid.UUID) -> TicketResponse:
        ticket = await self.tickets.get_mine(self.user.id, ticket_id)
        if ticket is None:
            raise NotFoundError(f"Ticket {ticket_id} was not found.")
        return to_ticket_response(ticket)

    async def cancel_ticket(self, ticket_id: uuid.UUID) -> TicketResponse:
        """
        IDEMPOTENT: cancelling an already-cancelled ticket returns it unchanged.
        Without the row lock and that rule, a double tap (or a retry) would
        run release_seat twice and put a seat back on sale that was never sold.
        """
        ticket = await self.tickets.get_mine(self.user.id, ticket_id, lock=True)
        if ticket is None:
            raise NotFoundError(f"Ticket {ticket_id} was not found.")
        if ticket.status == TicketStatus.CANCELLED:
            return to_ticket_response(ticket)
        if ticket.status == TicketStatus.CHECKED_IN:
            raise ConflictError("This ticket was already used at the door.")
        if ticket.event.starts_at <= datetime.now(UTC):
            raise RegistrationClosedError("The event has started; the ticket can't be cancelled any more.")

        ticket.status = TicketStatus.CANCELLED
        ticket.cancelled_at = datetime.now(UTC)
        await self.tickets.release_seat(ticket.ticket_type_id)
        await notify_seats_changed(self.db, ticket.event_id)  # Phase 7: a seat is free again
        await self.db.commit()
        return to_ticket_response(ticket)
