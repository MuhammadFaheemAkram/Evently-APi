"""
The `events` table: the heart of Evently.

    organizer ──< event ──< ticket_types        (Free, Standard, VIP, Workshop Pass)
                        └─< schedule_sessions   (the agenda)

NO LAZY LOADING IN ASYNC CODE (the most important async rule for models)
------------------------------------------------------------------------
In SpendWise, reading `transaction.account` when it wasn't loaded yet made
SQLAlchemy quietly run a SELECT right there ("lazy loading"). Convenient,
and with sync code it just works (though it can cause N+1 queries).

In async code it CAN'T work: `event.organizer` is a plain attribute read,
with no `await`, so there's no way to suspend while PostgreSQL answers.
SQLAlchemy raises `MissingGreenlet` instead, an error message that
says nothing useful about the real cause.

So every relationship here is `lazy="raise"`: reading one that wasn't
loaded raises a CLEAR error at once ("'Event.organizer' is not available
due to lazy='raise'"). The repository must say up front what it needs:

    select(Event).options(joinedload(Event.organizer), selectinload(Event.ticket_types))

That's more typing, but every query is visible in the repository: no hidden
SELECTs, no N+1 surprises. (Android: like Room, which never lazy-loads
relations either; you write a @Relation or a JOIN.)

THE STATE MACHINE (Phase 3, app/services/organizer_event_service.py)

    DRAFT ──publish──> PUBLISHED ──cancel──> CANCELLED
      │
      └──delete──> (gone)       only drafts can be deleted: once people may
                                hold tickets, an event is cancelled, never erased

DELETE RULES
  organizer_id   (default NO ACTION)  an organizer can't be deleted while it has events
  ticket_types / schedule_sessions → ON DELETE CASCADE (they're part of the event)
"""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, Computed, DateTime, Enum, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import EventCategory, EventStatus, LocationType

if TYPE_CHECKING:
    from app.models.organizer import Organizer
    from app.models.schedule_session import ScheduleSession
    from app.models.ticket_type import TicketType


class Event(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "events"

    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="ends_after_start"),
        # PHASE 3: the state machine's facts, guarded by the database too.
        # Whatever code changes `status`, it can't forget the matching timestamp.
        CheckConstraint("status <> 'PUBLISHED' OR published_at IS NOT NULL", name="published_has_published_at"),
        CheckConstraint("status <> 'CANCELLED' OR cancelled_at IS NOT NULL", name="cancelled_has_cancelled_at"),
        # The public list asks "PUBLISHED events, ordered by start time" on
        # every request. A PARTIAL index (only published rows) is smaller and
        # exactly matches that question. Drafts never touch it.
        # PHASE 4: (starts_at, id), the exact sort key of CURSOR paging, so
        # "the next 20 after (starts_at, id)" is one index range scan.
        Index(
            "ix_events_published_starts_at_id",
            "starts_at",
            "id",
            postgresql_where=text("status = 'PUBLISHED'"),
        ),
        # PHASE 4: full-text search. GIN = an "inverted index": for every word,
        # the list of rows containing it (like the index at the back of a book).
        Index("ix_events_search_vector", "search_vector", postgresql_using="gin"),
    )

    organizer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizers.id"), index=True)

    # PHASE 4: a COPY of the organizer's name, ONLY so the generated search
    # column below can include it (a generated column can't read another table).
    #
    # DENORMALIZATION: the same fact stored twice, on purpose. The price: it
    # must be kept in sync. Every place that sets it is explicit:
    #   - creating an event copies organizer.name (OrganizerEventService)
    #   - renaming an organizer updates all their events in the SAME transaction
    #     (OrganizerProfileService.update_profile)
    # NOT NULL, so code that forgets to set it fails loudly instead of creating
    # an event nobody can find by organizer.
    organizer_name: Mapped[str] = mapped_column(String(100))

    title: Mapped[str] = mapped_column(String(150))
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[EventCategory] = mapped_column(Enum(EventCategory, name="event_category"))
    status: Mapped[EventStatus] = mapped_column(
        Enum(EventStatus, name="event_status"),
        default=EventStatus.DRAFT,
    )

    # TIMESTAMPTZ: one exact moment. The app shows it in the phone's time zone.
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    location_type: Mapped[LocationType] = mapped_column(Enum(LocationType, name="location_type"))
    venue_name: Mapped[str | None] = mapped_column(String(150))
    address: Mapped[str | None] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(100))
    # PRIVATE: the online link is for ticket holders only, so the public
    # endpoints never return it (Phase 5 shows it on the ticket).
    meeting_url: Mapped[str | None] = mapped_column(String(500))

    banner_url: Mapped[str | None] = mapped_column(String(500))

    # PHASE 4: FULL-TEXT SEARCH. A GENERATED column: PostgreSQL computes it
    # from the other columns on every INSERT/UPDATE (we never write it), and
    # STORES it, so the GIN index above can index it.
    #
    #   to_tsvector('english', 'Design Systems Workshops')
    #     -> 'design':1 'system':2 'workshop':3      (lower-case, stemmed, no stop words)
    #
    # setweight A/B/C marks where a word came from (title > description >
    # place and organizer). Phase 4 matches on all of them; the weights are
    # there for ranking by relevance later.
    #
    # ONE document per event (including organizer_name) matters for
    # correctness: "guild -android" must look at all the event's words at
    # once. The first version matched the organizer's name separately and
    # returned the Android event for "guild -android" (tests/test_discovery.py).
    search_vector: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed(
            "setweight(to_tsvector('english'::regconfig, coalesce(title, '')), 'A') || "
            "setweight(to_tsvector('english'::regconfig, coalesce(description, '')), 'B') || "
            "setweight(to_tsvector('english'::regconfig, "
            "coalesce(venue_name, '') || ' ' || coalesce(city, '') || ' ' || organizer_name), 'C')",
            persisted=True,
        ),
        # Never loaded into Python: only SQL uses it (WHERE search_vector @@ ...).
        # deferred = not in normal SELECTs; raiseload = reading it in Python is
        # a clear error instead of a hidden query (the lazy="raise" idea, for a column).
        deferred=True,
        deferred_raiseload=True,
    )
    is_featured: Mapped[bool] = mapped_column(Boolean, default=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Phase 3: set by POST /organizer/events/{id}/cancel. The reason is shown
    # to ticket holders (Phase 6 sends it in the "event cancelled" notification).
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancellation_reason: Mapped[str | None] = mapped_column(String(500))

    organizer: Mapped["Organizer"] = relationship(back_populates="events", lazy="raise")
    ticket_types: Mapped[list["TicketType"]] = relationship(
        back_populates="event",
        lazy="raise",
        cascade="all, delete-orphan",
        order_by="TicketType.price",
    )
    sessions: Mapped[list["ScheduleSession"]] = relationship(
        back_populates="event",
        lazy="raise",
        cascade="all, delete-orphan",
        order_by="ScheduleSession.starts_at",
    )
