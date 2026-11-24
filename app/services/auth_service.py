"""
AuthService: accounts and sessions. SpendWise's logic (Phase 2 + 8A), made async.

    register        email + password + name -> new ATTENDEE (password hashed in a thread)
    login           email + password        -> access token + refresh token (a new family)
    refresh         refresh token           -> new access + new refresh token (rotation)
    logout          refresh token           -> that login's tokens revoked
    update_profile  name / avatar / time zone of the logged-in user

Reading tip: every `await` below is a point where this request steps aside
and the event loop serves others. There are two kinds:
  - await self.users...          waiting for PostgreSQL
  - await hash/verify_password   waiting for a worker thread doing Argon2
Neither blocks the loop.
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConflictError, ForbiddenError, UnauthorizedError
from app.core.rate_limit import RateLimiter, login_limits
from app.core.security import (
    create_access_token,
    hash_password,
    hash_refresh_token,
    new_refresh_token,
    verify_password,
    waste_time_like_a_password_check,
)
from app.models import RefreshToken, User, UserRole
from app.repositories import RefreshTokenRepository, UserRepository
from app.schemas import TokenResponse, UserRegister, UserUpdate

# The SAME message for "no such email" and "wrong password".
INVALID_LOGIN_MESSAGE = "Incorrect email or password."
INVALID_REFRESH_MESSAGE = "Your session has ended. Please log in again."

logger = logging.getLogger(__name__)


class AuthService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.users = UserRepository(db)
        self.refresh_tokens = RefreshTokenRepository(db)

    async def register(self, data: UserRegister) -> User:
        if await self.users.get_by_email(data.email) is not None:
            raise ConflictError("An account with this email already exists.")

        user = User(
            email=data.email,
            full_name=data.full_name,
            hashed_password=await hash_password(data.password),  # ~40 ms, in a thread
            role=UserRole.ATTENDEE,  # ALWAYS: nobody registers as organizer or admin
            is_active=True,
            time_zone=data.time_zone,
        )
        await self.users.add(user)
        # The unique email constraint is the real guard: two registrations of
        # the same email at the same moment both pass the check above; the
        # second INSERT fails, and the IntegrityError handler answers 409.
        await self.db.commit()
        return user

    async def login(self, email: str, password: str, client_ip: str) -> TokenResponse:
        email = email.strip().lower()
        # Phase 7: count this attempt BEFORE checking anything (committed at
        # once, so a failed login can't roll its own count back).
        per_ip, per_email = login_limits()
        limiter = RateLimiter(self.db)
        await limiter.hit(per_ip, client_ip)
        await limiter.hit(per_email, email)

        user = await self.users.get_by_email(email)

        if user is None:
            await waste_time_like_a_password_check(password)
            raise UnauthorizedError(INVALID_LOGIN_MESSAGE)

        if not await verify_password(password, user.hashed_password):
            raise UnauthorizedError(INVALID_LOGIN_MESSAGE)

        # A disabled user may still log in, but every protected endpoint answers
        # 403 (get_current_user), and refresh answers 403 too.
        response, _ = await self._issue_tokens(user, family_id=uuid.uuid4())
        await self.db.commit()
        return response

    async def refresh(self, refresh_token: str) -> TokenResponse:
        """
        unknown -> 401 · already used / revoked -> REUSE: revoke the family, 401
        expired -> 401 · user disabled -> 403 · otherwise rotate (same family)
        """
        now = datetime.now(UTC)
        stored = await self.refresh_tokens.get_by_hash_for_update(hash_refresh_token(refresh_token))
        if stored is None:
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)

        if stored.revoked_at is not None:
            logger.warning("Refresh token reuse detected; revoking family %s.", stored.family_id)
            await self.refresh_tokens.revoke_family(stored.family_id, now)
            await self.db.commit()  # keep the revocation even though we answer 401
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)

        if stored.expires_at <= now:
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)

        user = await self.users.get_by_id(stored.user_id)
        if user is None:
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)
        if not user.is_active:
            raise ForbiddenError("This account is disabled.")

        response, new_row = await self._issue_tokens(user, family_id=stored.family_id)
        stored.revoked_at = now
        stored.replaced_by_id = new_row.id
        await self.db.commit()  # old revoked + new stored: together or not at all
        return response

    async def logout(self, refresh_token: str) -> None:
        """Always succeeds (204). The access token still works until it expires."""
        stored = await self.refresh_tokens.get_by_hash_for_update(hash_refresh_token(refresh_token))
        if stored is not None:
            await self.refresh_tokens.revoke_family(stored.family_id, datetime.now(UTC))
        await self.db.commit()

    async def update_profile(self, user: User, data: UserUpdate) -> User:
        """
        Only fields that were SENT change (exclude_unset). An explicit null
        clears the avatar; for the required name and time zone it's ignored.
        """
        changes = data.model_dump(exclude_unset=True)
        if changes.get("full_name") is not None:
            user.full_name = changes["full_name"]
        if changes.get("time_zone") is not None:
            user.time_zone = changes["time_zone"]
        if "avatar_url" in changes:
            user.avatar_url = changes["avatar_url"]
        await self.db.commit()
        return user

    # --------------------------------------------------------------- helpers

    async def _issue_tokens(self, user: User, family_id: uuid.UUID) -> tuple[TokenResponse, RefreshToken]:
        access_expires_in = timedelta(minutes=settings.access_token_expire_minutes)
        refresh_expires_in = timedelta(days=settings.refresh_token_expire_days)

        plain_refresh = new_refresh_token()
        row = RefreshToken(
            user_id=user.id,
            token_hash=hash_refresh_token(plain_refresh),
            family_id=family_id,
            expires_at=datetime.now(UTC) + refresh_expires_in,
        )
        await self.refresh_tokens.add(row)

        response = TokenResponse(
            access_token=create_access_token(user.id, access_expires_in),
            expires_in=int(access_expires_in.total_seconds()),
            refresh_token=plain_refresh,  # the ONLY time the plain token exists on the server
            refresh_expires_in=int(refresh_expires_in.total_seconds()),
        )
        return response, row
