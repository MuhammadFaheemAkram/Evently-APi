"""
UserStateRepository (Phase 4): one user's saved events and session bookmarks.

Two patterns worth noticing:

1. IDEMPOTENT WRITES. Saving an already-saved event is not an error:
       INSERT ... ON CONFLICT DO NOTHING
   and removing an unsaved one is a DELETE that matches 0 rows. So the app
   can safely RETRY (a flaky network, a double tap) and always end up in the
   state it asked for. That's what HTTP's PUT and DELETE promise.

2. FLAGS FOR A WHOLE PAGE IN ONE QUERY. "Which of these 20 events did this
   user save?" is ONE query with `IN (...)`, not 20 lookups:
       SELECT event_id FROM saved_events WHERE user_id = ? AND event_id IN (?, ?, ...)
   The page then costs the same number of queries whether it shows 1 event or 100.
"""

import uuid

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Event, EventStatus, SavedEvent, ScheduleSession, SessionBookmark


class UserStateRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ------------------------------------------------------------ saved

    async def save_event(self, user_id: uuid.UUID, event_id: uuid.UUID) -> None:
        statement = insert(SavedEvent).values(user_id=user_id, event_id=event_id).on_conflict_do_nothing()
        await self.db.execute(statement)

    async def unsave_event(self, user_id: uuid.UUID, event_id: uuid.UUID) -> None:
        await self.db.execute(delete(SavedEvent).where(SavedEvent.user_id == user_id, SavedEvent.event_id == event_id))

    async def saved_event_ids(self, user_id: uuid.UUID, event_ids: list[uuid.UUID]) -> set[uuid.UUID]:
        if not event_ids:
            return set()  # no query for an empty page
        statement = select(SavedEvent.event_id).where(
            SavedEvent.user_id == user_id,
            SavedEvent.event_id.in_(event_ids),
        )
        return set((await self.db.scalars(statement)).all())

    # -------------------------------------------------------- bookmarks

    async def bookmark_session(self, user_id: uuid.UUID, session_id: uuid.UUID) -> None:
        statement = insert(SessionBookmark).values(user_id=user_id, session_id=session_id).on_conflict_do_nothing()
        await self.db.execute(statement)

    async def unbookmark_session(self, user_id: uuid.UUID, session_id: uuid.UUID) -> None:
        await self.db.execute(
            delete(SessionBookmark).where(SessionBookmark.user_id == user_id, SessionBookmark.session_id == session_id)
        )

    async def bookmarked_session_ids(self, user_id: uuid.UUID, session_ids: list[uuid.UUID]) -> set[uuid.UUID]:
        if not session_ids:
            return set()
        statement = select(SessionBookmark.session_id).where(
            SessionBookmark.user_id == user_id,
            SessionBookmark.session_id.in_(session_ids),
        )
        return set((await self.db.scalars(statement)).all())

    async def list_bookmarks(self, user_id: uuid.UUID) -> list[tuple[ScheduleSession, uuid.UUID, str]]:
        """
        "My agenda": bookmarked sessions of PUBLISHED events, in time order,
        with their event's id and title, in ONE query (two JOINs).
        `.all()` on a multi-column select gives rows of (session, event_id, title).
        """
        statement = (
            select(ScheduleSession, Event.id, Event.title)
            .join(SessionBookmark, SessionBookmark.session_id == ScheduleSession.id)
            .join(Event, Event.id == ScheduleSession.event_id)
            .where(SessionBookmark.user_id == user_id, Event.status == EventStatus.PUBLISHED)
            .order_by(ScheduleSession.starts_at, ScheduleSession.id)
        )
        rows = (await self.db.execute(statement)).all()
        results = []
        for session, event_id, event_title in rows:
            results.append((session, event_id, event_title))
        return results
