"""
AdminService (Phase 2): what only an ADMIN may do.

    create_organizer   give an existing user an organizer profile -> role ORGANIZER
    set_user_active    disable / re-enable an account

Why an admin creates organizer profiles (instead of "I'm an organizer" at
sign-up): organizers publish events that every user sees, so becoming one is
a trust decision. A real product might add an application form or ID checks;
the shape stays the same: a privileged person changes the role.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BusinessRuleError, ConflictError, NotFoundError
from app.models import Organizer, User, UserRole
from app.repositories import OrganizerRepository, UserRepository
from app.schemas import OrganizerCreate


class AdminService:
    def __init__(self, db: AsyncSession, admin: User):
        self.db = db
        self.admin = admin
        self.users = UserRepository(db)
        self.organizers = OrganizerRepository(db)

    async def create_organizer(self, data: OrganizerCreate) -> Organizer:
        user = await self.users.get_by_email(data.user_email)
        if user is None:
            raise NotFoundError("No user with this email. They must register first.")
        if user.role == UserRole.ADMIN:
            raise BusinessRuleError("An admin can't also be an organizer.")
        if await self.organizers.get_by_user_id(user.id) is not None:
            raise ConflictError("This user already manages an organizer profile.")
        if await self.organizers.get_by_name(data.name) is not None:
            raise ConflictError("An organizer with this name already exists.")

        organizer = Organizer(
            name=data.name,
            bio=data.bio,
            avatar_url=data.avatar_url,
            user_id=user.id,
        )
        await self.organizers.add(organizer)
        user.role = UserRole.ORGANIZER
        # ONE commit: the profile and the role change together, or neither.
        # (A user with role ORGANIZER and no profile would be stuck.)
        await self.db.commit()
        return organizer

    async def set_user_active(self, user_id: uuid.UUID, is_active: bool) -> User:
        user = await self.users.get_by_id(user_id)
        if user is None:
            raise NotFoundError(f"User {user_id} was not found.")
        if user.id == self.admin.id and not is_active:
            # Otherwise the last admin could lock everyone out by mistake.
            raise BusinessRuleError("You can't disable your own account.")
        user.is_active = is_active
        await self.db.commit()
        return user
