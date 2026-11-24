"""
PHASE 4: PER-USER STATE ON SHARED CONTENT.

An event is the same for everyone. "I saved it" and "I bookmarked this
session" are different for every user. That state lives in small LINK
tables: one row = one user + one thing.

    saved_events       (user_id, event_id)    the app's Saved screen (synced across devices)
    session_bookmarks  (user_id, session_id)  "my agenda"

COMPOSITE PRIMARY KEY (user_id, event_id), no separate `id`:
  - the pair IS the identity: a user saves an event at most once, and the
    primary key enforces that for free
  - "is this saved?" and "all my saved events" both use that index (user_id first)
  - saving twice becomes INSERT ... ON CONFLICT DO NOTHING (idempotent, as in
    SpendWise Phase 6), so PUT can be repeated safely

DELETE RULES: CASCADE both ways. Deleting a user or an event removes the
link rows. They mean nothing without either side.

Android analogy: a Room @Entity with primaryKeys = ["userId", "eventId"],
the classic many-to-many "cross-ref" table.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class SavedEvent(Base):
    __tablename__ = "saved_events"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    # index=True: "who saved this event?" (e.g. notify them when it changes, Phase 6).
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SessionBookmark(Base):
    __tablename__ = "session_bookmarks"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("schedule_sessions.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    bookmarked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
