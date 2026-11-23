"""
The `organizers` table: who runs events ("Mobile Craft Guild", "Sound Yard").

PHASE 2: an organizer profile can belong to a USER (`user_id`), the login
that manages it. An admin creates the profile for a user, and that user's
role becomes ORGANIZER.

Why `user_id` is NULLABLE (SpendWise Phase 2 did the opposite):
  - Phase 1's organizers already exist with no user, and there's no
    password we could invent for them in a migration.
  - A profile without a login is legitimate here: an organization imported
    or managed by an admin, whose events are still public.
UNIQUE: one user manages at most one profile, and a profile has at most one login.
ON DELETE SET NULL: deleting the user keeps the organizer and its public events.
"""

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.event import Event
    from app.models.user import User


class Organizer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "organizers"

    name: Mapped[str] = mapped_column(String(100), unique=True)
    bio: Mapped[str] = mapped_column(Text, default="")
    avatar_url: Mapped[str | None] = mapped_column(String(500))

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        unique=True,
    )

    # lazy="raise": see the big note in app/models/event.py.
    events: Mapped[list["Event"]] = relationship(back_populates="organizer", lazy="raise")
    user: Mapped["User | None"] = relationship(back_populates="organizer", lazy="raise")
