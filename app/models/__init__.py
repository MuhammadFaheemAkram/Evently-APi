"""
All models in one place. Importing this package registers every table on
Base.metadata, which Alembic and the tests need.
"""

from app.models.base import Base
from app.models.enums import (
    EventCategory,
    EventStatus,
    LocationType,
    NotificationKind,
    NotificationStatus,
    PriceType,
    TicketKind,
    TicketStatus,
    UserRole,
)
from app.models.event import Event
from app.models.notification import Notification
from app.models.organizer import Organizer
from app.models.rate_limit import RateLimitCounter
from app.models.refresh_token import RefreshToken
from app.models.schedule_session import ScheduleSession
from app.models.ticket import IdempotencyKey, Ticket
from app.models.ticket_type import TicketType
from app.models.user import User
from app.models.user_state import SavedEvent, SessionBookmark

__all__ = [
    "Base",
    "Event",
    "EventCategory",
    "EventStatus",
    "IdempotencyKey",
    "LocationType",
    "Notification",
    "NotificationKind",
    "NotificationStatus",
    "Organizer",
    "PriceType",
    "RateLimitCounter",
    "RefreshToken",
    "SavedEvent",
    "ScheduleSession",
    "SessionBookmark",
    "Ticket",
    "TicketKind",
    "TicketStatus",
    "TicketType",
    "User",
    "UserRole",
]
