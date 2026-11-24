"""
OrganizerProfileService (Phase 2): a logged-in ORGANIZER managing their own profile.
Phase 3 adds their events (create, edit, publish, cancel) next to it.

The service receives the organizer profile from the `CurrentOrganizer`
dependency (app/api/deps.py), so it can only ever touch THAT profile: there's
no organizer id in the URL to tamper with.
"""

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError
from app.models import Event, Organizer
from app.repositories import OrganizerRepository
from app.schemas import OrganizerProfileUpdate


class OrganizerProfileService:
    def __init__(self, db: AsyncSession, organizer: Organizer):
        self.db = db
        self.organizer = organizer
        self.organizers = OrganizerRepository(db)

    def get_profile(self) -> Organizer:
        # Already loaded by the dependency: nothing to wait for, so plain `def`.
        return self.organizer

    async def update_profile(self, data: OrganizerProfileUpdate) -> Organizer:
        changes = data.model_dump(exclude_unset=True)

        new_name = changes.get("name")
        if new_name is not None:
            # Renaming to ANOTHER organizer's name is a conflict; changing only
            # the capitals of your own name is fine.
            is_different_name = new_name.lower() != self.organizer.name.lower()
            if is_different_name and await self.organizers.get_by_name(new_name) is not None:
                raise ConflictError("An organizer with this name already exists.")
            self.organizer.name = new_name
            # Phase 4: keep the denormalized copy on every event in sync, in the
            # SAME transaction (one UPDATE for all of them). Otherwise searching
            # for the new name would miss this organizer's events.
            await self.db.execute(
                update(Event).where(Event.organizer_id == self.organizer.id).values(organizer_name=new_name)
            )

        if changes.get("bio") is not None:
            self.organizer.bio = changes["bio"]
        if "avatar_url" in changes:
            self.organizer.avatar_url = changes["avatar_url"]

        await self.db.commit()
        return self.organizer
