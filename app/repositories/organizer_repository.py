"""OrganizerRepository: queries for the `organizers` table (async, see event_repository.py)."""

import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Event, EventStatus, Organizer


class OrganizerRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_by_id(self, organizer_id: uuid.UUID) -> Organizer | None:
        # db.get() looks in the session's identity map first, then runs a SELECT.
        return await self.db.get(Organizer, organizer_id)

    async def get_by_user_id(self, user_id: uuid.UUID) -> Organizer | None:
        """The profile a logged-in organizer manages (Phase 2)."""
        return (await self.db.scalars(select(Organizer).where(Organizer.user_id == user_id))).first()

    async def get_by_name(self, name: str) -> Organizer | None:
        """Case-insensitive, for the "name already taken" check."""
        statement = select(Organizer).where(func.lower(Organizer.name) == name.lower())
        return (await self.db.scalars(statement)).first()

    async def add(self, organizer: Organizer) -> Organizer:
        self.db.add(organizer)
        await self.db.flush()
        return organizer

    async def count_upcoming_events(self, organizer_id: uuid.UUID, now: datetime) -> int:
        """Published events of this organizer that haven't ended yet (the app's totalEvents)."""
        statement = select(func.count(Event.id)).where(
            Event.organizer_id == organizer_id,
            Event.status == EventStatus.PUBLISHED,
            Event.ends_at > now,
        )
        return (await self.db.scalar(statement)) or 0
