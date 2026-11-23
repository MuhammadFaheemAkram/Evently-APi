"""
All models in one place. Importing this package registers every table on
Base.metadata, which Alembic and the tests need.
"""

from app.models.base import Base
from app.models.enums import EventCategory, EventStatus, LocationType, PriceType, TicketKind
from app.models.event import Event
from app.models.organizer import Organizer
from app.models.schedule_session import ScheduleSession
from app.models.ticket_type import TicketType

__all__ = [
    "Base",
    "Event",
    "EventCategory",
    "EventStatus",
    "LocationType",
    "Organizer",
    "PriceType",
    "ScheduleSession",
    "TicketKind",
    "TicketType",
]
