"""
Enumerations shared by models (database) and schemas (JSON).

`StrEnum` members ARE strings: EventCategory.MUSIC == "MUSIC" is True, so they
serialize to JSON as plain text, matching the Android app's enum names.

Android analogy: `enum class EventCategory { TECHNOLOGY, BUSINESS, ... }`.
"""

from enum import StrEnum


class UserRole(StrEnum):
    """
    What a user may do (Phase 2). One role per user, stored on `users.role`:

        ATTENDEE   everyone who registers: browse, save, RSVP (later phases)
        ORGANIZER  has an organizer profile and manages its events (Phase 3)
        ADMIN      creates organizer profiles, disables accounts

    Nobody can choose their role at registration: an admin makes a user an
    ORGANIZER, and the first ADMIN is created with scripts/create_admin.py.
    """

    ATTENDEE = "ATTENDEE"
    ORGANIZER = "ORGANIZER"
    ADMIN = "ADMIN"


class EventCategory(StrEnum):
    """The 8 categories of the Android app (domain/model/EventCategory.kt)."""

    TECHNOLOGY = "TECHNOLOGY"
    BUSINESS = "BUSINESS"
    DESIGN = "DESIGN"
    SPORTS = "SPORTS"
    EDUCATION = "EDUCATION"
    MUSIC = "MUSIC"
    COMMUNITY = "COMMUNITY"
    HEALTH = "HEALTH"


class EventStatus(StrEnum):
    """
    Where an event is in its life (organizers change it from Phase 3):

        DRAFT ──publish──> PUBLISHED ──cancel──> CANCELLED

    Only PUBLISHED events are visible to the public. A draft or a cancelled
    event answers 404 on the public endpoints, as if it didn't exist.
    """

    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"
    CANCELLED = "CANCELLED"


class LocationType(StrEnum):
    """Same values as the app's EventLocationType."""

    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"
    HYBRID = "HYBRID"


class TicketKind(StrEnum):
    """The app's TicketType: Free, Standard, VIP, Workshop Pass."""

    FREE = "FREE"
    STANDARD = "STANDARD"
    VIP = "VIP"
    WORKSHOP_PASS = "WORKSHOP_PASS"


class TicketStatus(StrEnum):
    """
    A ticket's life (Phase 5):

        REGISTERED ──check in at the door──> CHECKED_IN
            │
            └──cancel (before the event starts)──> CANCELLED   (the seat goes back on sale)

    The app's RsvpStatus (REGISTERED / CANCELLED) plus CHECKED_IN for the door.
    """

    REGISTERED = "REGISTERED"
    CHECKED_IN = "CHECKED_IN"
    CANCELLED = "CANCELLED"


class NotificationKind(StrEnum):
    """What happened (Phase 6). The worker turns it into a title and text when it sends."""

    RSVP_CONFIRMED = "RSVP_CONFIRMED"
    EVENT_REMINDER = "EVENT_REMINDER"
    EVENT_CANCELLED = "EVENT_CANCELLED"


class NotificationStatus(StrEnum):
    """
    A notification's life in the OUTBOX (Phase 6):

        PENDING ──worker claims it──> SENDING ──push accepted──> SENT
           ^                            │
           └──── retry later ───────────┤ (push failed, attempts left)
                                        ├──> FAILED   (no attempts left)
                                        └──> SKIPPED  (no longer true: ticket cancelled, event over)

    A SENDING row whose lease ran out (the worker crashed mid-send) is picked
    up again by the next worker run.
    """

    PENDING = "PENDING"
    SENDING = "SENDING"
    SENT = "SENT"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


class PriceType(StrEnum):
    """
    NOT stored: calculated from an event's ticket types (FREE if every ticket
    costs 0, otherwise PAID). The app shows it as a label and filters by it.
    """

    FREE = "FREE"
    PAID = "PAID"
