"""
OrganizerEventService (Phase 3): a logged-in ORGANIZER managing their own events.

THE STATE MACHINE

    DRAFT ──publish──> PUBLISHED ──cancel──> CANCELLED
      │
      └──delete──> (gone)

Each action is ALLOWED only from certain states. The table below is the
single source of truth; every action asks it before doing anything:

    publish  DRAFT       ("only drafts can be published")
    cancel   PUBLISHED   (a draft has no tickets yet: delete it instead)
    delete   DRAFT       (once people may hold tickets: cancel, never erase)

Android analogy: a sealed UiState plus a reducer that refuses impossible
transitions, except here a refusal is a 409 the client must handle.

WHAT CAN STILL BE EDITED (the "editable" rule)
    DRAFT       everything
    PUBLISHED   until it starts; must stay publishable (checklist re-run)
    CANCELLED   nothing (read-only history)

Every changing action loads the event WITH A ROW LOCK (lock=True), so two
requests on the same event take turns (see the repository).
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BusinessRuleError, ConflictError, NotFoundError
from app.core.live_seats import notify_seats_changed
from app.models import (
    Event,
    EventStatus,
    LocationType,
    Organizer,
    ScheduleSession,
    TicketKind,
    TicketStatus,
    TicketType,
)
from app.repositories import NotificationRepository, OrganizerEventRepository, TicketRepository
from app.schemas import (
    AttendeeResponse,
    CheckInResponse,
    EventCreate,
    EventUpdate,
    OrganizerEventResponse,
    OrganizerEventSummary,
    OrganizerSessionResponse,
    OrganizerTicketTypeResponse,
    SessionCreate,
    SessionUpdate,
    TicketTypeCreate,
    TicketTypeUpdate,
)

# Which states each action may start from.
ALLOWED_FROM = {
    "publish": {EventStatus.DRAFT},
    "cancel": {EventStatus.PUBLISHED},
    "delete": {EventStatus.DRAFT},
}

REFUSAL_MESSAGES = {
    "publish": "Only a draft can be published.",
    "cancel": "Only a published event can be cancelled (delete a draft instead).",
    "delete": "Only a draft can be deleted. Cancel a published event instead.",
}

# Phase 5: the door opens this long before the event starts.
CHECK_IN_OPENS_BEFORE = timedelta(hours=2)

# PATCH: fields that may be cleared with an explicit null (all optional columns).
CLEARABLE_EVENT_FIELDS = {"venue_name", "address", "city", "meeting_url", "banner_url"}


def problem(field: str, message: str) -> dict:
    """One entry of an error list, the same shape as validation errors."""
    return {"field": field, "location": "event", "message": message}


def publish_problems(event: Event, now: datetime) -> list[dict]:
    """
    Everything that stops this event from being published, ALL at once, so
    the organizer fixes the whole list in one go, not one 422 at a time.
    """
    problems = []
    if event.starts_at <= now:
        problems.append(problem("startsAt", "The event must start in the future."))
    if not event.description.strip():
        problems.append(problem("description", "Add a description."))
    if len(event.ticket_types) == 0:
        problems.append(problem("ticketTypes", "Add at least one ticket type."))

    needs_venue = event.location_type in (LocationType.OFFLINE, LocationType.HYBRID)
    needs_link = event.location_type in (LocationType.ONLINE, LocationType.HYBRID)
    if needs_venue:
        if not event.venue_name:
            problems.append(problem("venueName", "An in-person event needs a venue name."))
        if not event.address:
            problems.append(problem("address", "An in-person event needs an address."))
        if not event.city:
            problems.append(problem("city", "An in-person event needs a city."))
    if needs_link and not event.meeting_url:
        problems.append(problem("meetingUrl", "An online event needs a meeting link."))

    for session in event.sessions:
        if session.starts_at < event.starts_at or session.ends_at > event.ends_at:
            problems.append(problem("sessions", f"Session '{session.title}' is outside the event's time."))
    return problems


def seats_sold(event: Event) -> int:
    total = 0
    for ticket_type in event.ticket_types:
        total += ticket_type.sold
    return total


def seats_left(event: Event) -> int:
    total = 0
    for ticket_type in event.ticket_types:
        total += ticket_type.seats_left
    return total


def to_ticket_type_response(ticket_type: TicketType) -> OrganizerTicketTypeResponse:
    return OrganizerTicketTypeResponse.model_validate(ticket_type)


def to_session_response(session: ScheduleSession) -> OrganizerSessionResponse:
    return OrganizerSessionResponse.model_validate(session)


def to_event_response(event: Event) -> OrganizerEventResponse:
    ticket_types = []
    for ticket_type in event.ticket_types:
        ticket_types.append(to_ticket_type_response(ticket_type))
    sessions = []
    for session in event.sessions:
        sessions.append(to_session_response(session))
    return OrganizerEventResponse(
        id=event.id,
        title=event.title,
        description=event.description,
        category=event.category,
        status=event.status,
        starts_at=event.starts_at,
        ends_at=event.ends_at,
        location_type=event.location_type,
        venue_name=event.venue_name,
        address=event.address,
        city=event.city,
        meeting_url=event.meeting_url,
        banner_url=event.banner_url,
        is_featured=event.is_featured,
        published_at=event.published_at,
        cancelled_at=event.cancelled_at,
        cancellation_reason=event.cancellation_reason,
        created_at=event.created_at,
        updated_at=event.updated_at,
        attendee_count=seats_sold(event),
        ticket_types=ticket_types,
        sessions=sessions,
    )


def to_event_summary(event: Event) -> OrganizerEventSummary:
    return OrganizerEventSummary(
        id=event.id,
        title=event.title,
        status=event.status,
        category=event.category,
        starts_at=event.starts_at,
        ends_at=event.ends_at,
        attendee_count=seats_sold(event),
        seats_left=seats_left(event),
        ticket_type_count=len(event.ticket_types),
        session_count=len(event.sessions),
    )


class OrganizerEventService:
    def __init__(self, db: AsyncSession, organizer: Organizer):
        self.db = db
        self.organizer = organizer
        self.events = OrganizerEventRepository(db)
        self.tickets = TicketRepository(db)
        self.notifications = NotificationRepository(db)

    # ------------------------------------------------------------ loading

    async def _load(self, event_id: uuid.UUID, lock: bool = False) -> Event:
        event = await self.events.get_owned(self.organizer.id, event_id, lock=lock)
        if event is None:
            # Unknown OR another organizer's event: the same 404.
            raise NotFoundError(f"Event {event_id} was not found.")
        return event

    def _check_allowed(self, action: str, event: Event) -> None:
        if event.status not in ALLOWED_FROM[action]:
            raise ConflictError(REFUSAL_MESSAGES[action])

    def _check_editable(self, event: Event, now: datetime) -> None:
        if event.status == EventStatus.CANCELLED:
            raise ConflictError("A cancelled event can't be changed.")
        if event.status == EventStatus.PUBLISHED and event.starts_at <= now:
            raise ConflictError("This event has already started and can't be changed.")

    def _check_still_publishable(self, event: Event, now: datetime) -> None:
        """A PUBLISHED event must never become incomplete through an edit."""
        if event.status == EventStatus.PUBLISHED:
            problems = publish_problems(event, now)
            if problems:
                raise BusinessRuleError("This change would leave the published event incomplete.", errors=problems)

    def _check_session_inside_event(self, event: Event, starts_at: datetime, ends_at: datetime) -> None:
        if starts_at < event.starts_at or ends_at > event.ends_at:
            raise BusinessRuleError("A session must take place within the event's start and end time.")

    # ------------------------------------------------------------- events

    async def list_events(self, status: EventStatus | None) -> list[OrganizerEventSummary]:
        events = await self.events.list_owned(self.organizer.id, status)
        results = []
        for event in events:
            results.append(to_event_summary(event))
        return results

    async def get_event(self, event_id: uuid.UUID) -> OrganizerEventResponse:
        return to_event_response(await self._load(event_id))

    async def create_event(self, data: EventCreate) -> OrganizerEventResponse:
        if data.starts_at <= datetime.now(UTC):
            raise BusinessRuleError("An event must start in the future.")
        event = Event(
            organizer_id=self.organizer.id,
            # Phase 4: the denormalized copy the search column reads (see models/event.py).
            organizer_name=self.organizer.name,
            status=EventStatus.DRAFT,
            is_featured=False,  # featuring is an editorial decision, not the organizer's
            # Start with EMPTY collections. On a brand-new object SQLAlchemy has
            # nothing to load, but after flush an untouched collection counts as
            # "not loaded", and lazy="raise" would refuse to read it.
            ticket_types=[],
            sessions=[],
            **data.model_dump(),
        )
        await self.events.add(event)
        await self.db.commit()
        return to_event_response(event)

    async def update_event(self, event_id: uuid.UUID, data: EventUpdate) -> OrganizerEventResponse:
        now = datetime.now(UTC)
        event = await self._load(event_id, lock=True)
        self._check_editable(event, now)

        changes = data.model_dump(exclude_unset=True)
        for field_name, new_value in changes.items():
            if new_value is None and field_name not in CLEARABLE_EVENT_FIELDS:
                continue  # required columns: an explicit null is ignored
            setattr(event, field_name, new_value)

        # Rules on the MERGED event (the patch alone can't see them).
        if event.ends_at <= event.starts_at:
            raise BusinessRuleError("endsAt must be after startsAt.")
        if ("starts_at" in changes or "ends_at" in changes) and event.starts_at <= now:
            raise BusinessRuleError("An event must start in the future.")
        for session in event.sessions:
            if session.starts_at < event.starts_at or session.ends_at > event.ends_at:
                raise BusinessRuleError(
                    f"Session '{session.title}' would fall outside the new event time. Move it first."
                )
        self._check_still_publishable(event, now)

        await self.db.commit()
        return to_event_response(event)

    async def publish(self, event_id: uuid.UUID) -> OrganizerEventResponse:
        now = datetime.now(UTC)
        event = await self._load(event_id, lock=True)
        self._check_allowed("publish", event)

        problems = publish_problems(event, now)
        if problems:
            raise BusinessRuleError("The event isn't ready to publish.", errors=problems)

        event.status = EventStatus.PUBLISHED
        event.published_at = now
        await self.db.commit()
        return to_event_response(event)

    async def cancel(self, event_id: uuid.UUID, reason: str) -> OrganizerEventResponse:
        now = datetime.now(UTC)
        event = await self._load(event_id, lock=True)
        self._check_allowed("cancel", event)
        if event.ends_at <= now:
            raise ConflictError("This event is already over.")

        event.status = EventStatus.CANCELLED
        event.cancelled_at = now
        event.cancellation_reason = reason
        # Phase 6: an "event cancelled" notification for EVERY ticket holder,
        # queued IN THIS SAME TRANSACTION (one INSERT ... SELECT). If the
        # commit fails, nobody is told about a cancellation that didn't happen.
        await self.notifications.enqueue_event_cancelled(event.id)
        await notify_seats_changed(self.db, event.id)  # Phase 7: live viewers see "closed"
        await self.db.commit()
        return to_event_response(event)

    async def delete(self, event_id: uuid.UUID) -> None:
        event = await self._load(event_id, lock=True)
        self._check_allowed("delete", event)
        await self.events.delete(event)  # ticket types and sessions go too (CASCADE)
        await self.db.commit()

    # ------------------------------------------------- attendees (Phase 5)

    async def list_attendees(self, event_id: uuid.UUID) -> list[AttendeeResponse]:
        event = await self._load(event_id)  # 404 unless it's MY event
        tickets = await self.tickets.list_for_event(event.id)
        results = []
        for ticket in tickets:
            results.append(
                AttendeeResponse(
                    ticket_id=ticket.id,
                    attendee_name=ticket.user.full_name,
                    attendee_email=ticket.user.email,
                    ticket_kind=ticket.ticket_type.kind,
                    status=ticket.status,
                    attendee_note=ticket.attendee_note,
                    registered_at=ticket.created_at,
                    checked_in_at=ticket.checked_in_at,
                )
            )
        return results

    async def check_in(self, code: str) -> CheckInResponse:
        """
        Scan a ticket at the door. IDEMPOTENT: scanning the same code again
        answers 200 with alreadyCheckedIn=true (scanners retry; people scan
        twice). A code for ANOTHER organizer's event is 404, as if unknown.
        """
        now = datetime.now(UTC)
        ticket = await self.tickets.get_by_code_for_organizer(code, self.organizer.id)
        if ticket is None:
            raise NotFoundError("No ticket with this code for your events.")
        event = ticket.event
        if ticket.status == TicketStatus.CANCELLED:
            raise ConflictError("This ticket was cancelled.")
        if event.status != EventStatus.PUBLISHED:
            raise ConflictError("This event was cancelled.")

        already = ticket.status == TicketStatus.CHECKED_IN
        if not already:
            if now < event.starts_at - CHECK_IN_OPENS_BEFORE:
                raise ConflictError("Check-in opens 2 hours before the event starts.")
            if now >= event.ends_at:
                raise ConflictError("This event is over.")
            ticket.status = TicketStatus.CHECKED_IN
            ticket.checked_in_at = now
            await self.db.commit()

        return CheckInResponse(
            ticket_id=ticket.id,
            event_title=event.title,
            attendee_name=ticket.user.full_name,
            ticket_kind=ticket.ticket_type.kind,
            status=ticket.status,
            checked_in_at=ticket.checked_in_at,
            already_checked_in=already,
        )

    # ------------------------------------------------------- ticket types

    def _find_ticket_type(self, event: Event, ticket_type_id: uuid.UUID) -> TicketType:
        for ticket_type in event.ticket_types:
            if ticket_type.id == ticket_type_id:
                return ticket_type
        raise NotFoundError(f"Ticket type {ticket_type_id} was not found on this event.")

    async def add_ticket_type(self, event_id: uuid.UUID, data: TicketTypeCreate) -> OrganizerTicketTypeResponse:
        event = await self._load(event_id, lock=True)
        self._check_editable(event, datetime.now(UTC))
        for existing in event.ticket_types:
            if existing.kind == data.kind:
                raise ConflictError(f"This event already has a {data.kind} ticket type.")

        ticket_type = TicketType(**data.model_dump(), sold=0)
        event.ticket_types.append(ticket_type)  # event_id is filled in at flush
        await notify_seats_changed(self.db, event.id)  # Phase 7
        await self.db.commit()
        return to_ticket_type_response(ticket_type)

    async def update_ticket_type(
        self, event_id: uuid.UUID, ticket_type_id: uuid.UUID, data: TicketTypeUpdate
    ) -> OrganizerTicketTypeResponse:
        event = await self._load(event_id, lock=True)
        self._check_editable(event, datetime.now(UTC))
        ticket_type = self._find_ticket_type(event, ticket_type_id)

        if data.capacity is not None:
            if data.capacity < ticket_type.sold:
                raise BusinessRuleError(
                    f"{ticket_type.sold} tickets are already sold; the capacity can't go below that."
                )
            ticket_type.capacity = data.capacity

        if data.price is not None and data.price != ticket_type.price:
            if ticket_type.sold > 0:
                raise ConflictError("The price can't change after tickets have been sold.")
            if ticket_type.kind == TicketKind.FREE and data.price != 0:
                raise BusinessRuleError("A FREE ticket must have price 0.")
            if ticket_type.kind != TicketKind.FREE and data.price == 0:
                raise BusinessRuleError("A paid ticket kind needs a price above 0.")
            ticket_type.price = data.price

        await notify_seats_changed(self.db, event.id)  # Phase 7
        await self.db.commit()
        return to_ticket_type_response(ticket_type)

    async def delete_ticket_type(self, event_id: uuid.UUID, ticket_type_id: uuid.UUID) -> None:
        event = await self._load(event_id, lock=True)
        self._check_editable(event, datetime.now(UTC))
        ticket_type = self._find_ticket_type(event, ticket_type_id)
        if ticket_type.sold > 0:
            raise ConflictError("Tickets of this type have been sold; it can't be deleted.")
        if event.status == EventStatus.PUBLISHED and len(event.ticket_types) == 1:
            raise BusinessRuleError("A published event needs at least one ticket type.")

        # Removing it from the loaded collection + cascade="all, delete-orphan"
        # on Event.ticket_types -> SQLAlchemy sends the DELETE at commit.
        event.ticket_types.remove(ticket_type)
        await notify_seats_changed(self.db, event.id)  # Phase 7
        await self.db.commit()

    # ----------------------------------------------------------- sessions

    def _find_session(self, event: Event, session_id: uuid.UUID) -> ScheduleSession:
        for session in event.sessions:
            if session.id == session_id:
                return session
        raise NotFoundError(f"Session {session_id} was not found on this event.")

    async def add_session(self, event_id: uuid.UUID, data: SessionCreate) -> OrganizerSessionResponse:
        event = await self._load(event_id, lock=True)
        self._check_editable(event, datetime.now(UTC))
        self._check_session_inside_event(event, data.starts_at, data.ends_at)

        session = ScheduleSession(**data.model_dump())
        event.sessions.append(session)
        await self.db.commit()
        return to_session_response(session)

    async def update_session(
        self, event_id: uuid.UUID, session_id: uuid.UUID, data: SessionUpdate
    ) -> OrganizerSessionResponse:
        event = await self._load(event_id, lock=True)
        self._check_editable(event, datetime.now(UTC))
        session = self._find_session(event, session_id)

        changes = data.model_dump(exclude_unset=True)
        for field_name, new_value in changes.items():
            if new_value is None and field_name != "speaker_name":
                continue
            setattr(session, field_name, new_value)
        if session.ends_at <= session.starts_at:
            raise BusinessRuleError("endsAt must be after startsAt.")
        self._check_session_inside_event(event, session.starts_at, session.ends_at)

        await self.db.commit()
        return to_session_response(session)

    async def delete_session(self, event_id: uuid.UUID, session_id: uuid.UUID) -> None:
        event = await self._load(event_id, lock=True)
        self._check_editable(event, datetime.now(UTC))
        session = self._find_session(event, session_id)
        event.sessions.remove(session)
        await self.db.commit()
