"""
MeService (Phase 4): the logged-in user's personal state: saved events and
session bookmarks. Every method acts on `self.user` only.

Save / bookmark only things the PUBLIC can see (published events and their
sessions); anything else is 404, as if it didn't exist.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.models import User
from app.repositories import EventRepository, NotificationRepository, UserStateRepository
from app.schemas import BookmarkedSessionResponse, EventFilters, EventPage, NotificationResponse
from app.services.event_service import EventService


class MeService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user
        self.events = EventRepository(db)
        self.user_state = UserStateRepository(db)
        self.notifications = NotificationRepository(db)
        self.event_service = EventService(db, user)

    async def save_event(self, event_id: uuid.UUID) -> None:
        if not await self.events.is_published(event_id):
            raise NotFoundError(f"Event {event_id} was not found.")
        await self.user_state.save_event(self.user.id, event_id)
        await self.db.commit()

    async def unsave_event(self, event_id: uuid.UUID) -> None:
        # No 404 for "wasn't saved": removing something that isn't there is
        # already the state the client wants (idempotent DELETE).
        await self.user_state.unsave_event(self.user.id, event_id)
        await self.db.commit()

    async def list_saved_events(self, filters: EventFilters) -> EventPage:
        """The same list, filters and cursor as GET /events, limited to my saved events."""
        return await self.event_service.list_events(filters, saved_by=self.user.id)

    async def bookmark_session(self, session_id: uuid.UUID) -> None:
        if not await self.events.is_published_session(session_id):
            raise NotFoundError(f"Session {session_id} was not found.")
        await self.user_state.bookmark_session(self.user.id, session_id)
        await self.db.commit()

    async def unbookmark_session(self, session_id: uuid.UUID) -> None:
        await self.user_state.unbookmark_session(self.user.id, session_id)
        await self.db.commit()

    async def list_bookmarks(self) -> list[BookmarkedSessionResponse]:
        rows = await self.user_state.list_bookmarks(self.user.id)
        results = []
        for session, event_id, event_title in rows:
            results.append(
                BookmarkedSessionResponse(
                    id=session.id,
                    title=session.title,
                    speaker_name=session.speaker_name,
                    starts_at=session.starts_at,
                    ends_at=session.ends_at,
                    is_bookmarked=True,
                    event_id=event_id,
                    event_title=event_title,
                )
            )
        return results

    async def list_notifications(self, limit: int) -> list[NotificationResponse]:
        """Phase 6: the inbox: notifications that were actually SENT, newest first."""
        rows = await self.notifications.list_sent_for_user(self.user.id, limit)
        results = []
        for row in rows:
            results.append(
                NotificationResponse(
                    id=row.id,
                    kind=row.kind,
                    event_id=row.event_id,
                    title=row.title,
                    body=row.body,
                    sent_at=row.sent_at,
                )
            )
        return results
