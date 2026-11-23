"""
The `schedule_sessions` table: an event's agenda ("Welcome and check-in, 18:00-18:30").

Users will bookmark sessions in Phase 4. The app's `day` number (day 1, day 2
of a multi-day event) is not stored: the app calculates it from the start time.
"""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.event import Event


class ScheduleSession(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "schedule_sessions"

    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="ends_after_start"),
        # "This event's sessions in time order": one index answers both parts.
        Index("ix_schedule_sessions_event_id_starts_at", "event_id", "starts_at"),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(150))
    speaker_name: Mapped[str | None] = mapped_column(String(100))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    event: Mapped["Event"] = relationship(back_populates="sessions", lazy="raise")
