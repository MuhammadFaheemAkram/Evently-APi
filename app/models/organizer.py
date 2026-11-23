"""
The `organizers` table: who runs events ("Mobile Craft Guild", "Sound Yard").

In Phase 1 organizers are created by the seed script. Phase 2 links each one
to a user account (`user_id`), so the organizer can log in and manage events.
"""

from typing import TYPE_CHECKING

from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.event import Event


class Organizer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "organizers"

    name: Mapped[str] = mapped_column(String(100), unique=True)
    bio: Mapped[str] = mapped_column(Text, default="")
    avatar_url: Mapped[str | None] = mapped_column(String(500))

    # lazy="raise": see the big note in app/models/event.py.
    events: Mapped[list["Event"]] = relationship(back_populates="organizer", lazy="raise")
