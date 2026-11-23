"""
Enumerations shared by models (database) and schemas (JSON).

`StrEnum` members ARE strings: EventCategory.MUSIC == "MUSIC" is True, so they
serialize to JSON as plain text, matching the Android app's enum names.

Android analogy: `enum class EventCategory { TECHNOLOGY, BUSINESS, ... }`.
"""

from enum import StrEnum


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


class PriceType(StrEnum):
    """
    NOT stored: calculated from an event's ticket types (FREE if every ticket
    costs 0, otherwise PAID). The app shows it as a label and filters by it.
    """

    FREE = "FREE"
    PAID = "PAID"
