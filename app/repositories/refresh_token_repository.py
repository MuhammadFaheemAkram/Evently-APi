"""
RefreshTokenRepository: queries for `refresh_tokens` (SpendWise Phase 8A, made async).
"""

import uuid
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import RefreshToken


class RefreshTokenRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def add(self, token: RefreshToken) -> RefreshToken:
        self.db.add(token)
        await self.db.flush()  # gives token.id, needed for replaced_by_id
        return token

    async def get_by_hash_for_update(self, token_hash: str) -> RefreshToken | None:
        """
        Find a token by its hash and LOCK the row (FOR UPDATE) until commit.

        Two refreshes with the same token at the same moment: the first locks
        the row and rotates it; the second WAITS at this line (an `await`, so
        in async code it waits without blocking anyone else) until the first
        commits, then reads revoked_at already set and is treated as a reuse.

        populate_existing=True: if the session already had this row in memory,
        overwrite it with the freshly locked values instead of keeping the
        old ones (the identity-map gotcha from SpendWise Phase 4).

        tests/test_refresh_tokens.py fires two refreshes at once with
        asyncio.gather to prove this (SpendWise's TestClient couldn't do that).
        """
        statement = (
            select(RefreshToken)
            .where(RefreshToken.token_hash == token_hash)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await self.db.scalars(statement)).first()

    async def revoke_family(self, family_id: uuid.UUID, now: datetime) -> None:
        """Revoke every still-active token of one login (one UPDATE statement)."""
        statement = (
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await self.db.execute(statement)
