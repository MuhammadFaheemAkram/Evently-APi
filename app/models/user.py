"""
The `users` table (Phase 2): everyone who logs in, whatever their role.

Unlike SpendWise, where every row belonged to one user, most Evently data is
SHARED: an event is public and belongs to an organizer. Users get their own
rows later (tickets, saved events, bookmarks), and organizers are users with
role ORGANIZER plus a profile in `organizers`.
"""

from typing import TYPE_CHECKING

from sqlalchemy import Enum, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import UserRole

if TYPE_CHECKING:
    from app.models.organizer import Organizer


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"

    # Stored lower-case (the schema normalizes it), so UNIQUE is enough to stop
    # "Ali@x.com" and "ali@x.com" from both registering. 320 = max email length.
    email: Mapped[str] = mapped_column(String(320), unique=True)
    full_name: Mapped[str] = mapped_column(String(100))
    avatar_url: Mapped[str | None] = mapped_column(String(500))

    # NEVER the password itself, only its Argon2 hash (app/core/security.py).
    hashed_password: Mapped[str] = mapped_column(String(255))

    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role"),
        default=UserRole.ATTENDEE,
        server_default=UserRole.ATTENDEE.value,
    )

    # A disabled account can't use the API (403), but its data is kept.
    is_active: Mapped[bool] = mapped_column(default=True, server_default="true")

    # The phone's IANA time zone ("Asia/Karachi"). Reminders (Phase 6) use it.
    time_zone: Mapped[str] = mapped_column(String(64), default="UTC", server_default="UTC")

    # An ORGANIZER's profile (None for everyone else). lazy="raise" as always.
    organizer: Mapped["Organizer | None"] = relationship(back_populates="user", lazy="raise")

    def __repr__(self) -> str:
        return f"<User {self.email!r} {self.role}>"
