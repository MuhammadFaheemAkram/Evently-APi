"""
FastAPI dependencies (dependency injection), as in SpendWise.

ASYNC: every dependency here is `async def`. A plain `def` dependency would
be sent to the thread pool on every request, a hop we don't need when
nothing blocks.

PHASE 2: WHO ARE YOU, AND WHAT MAY YOU DO?
------------------------------------------
    Authorization: Bearer <token>
        -> get_current_user()       401 no/bad token · 403 disabled       "authentication"
        -> require_role(ADMIN)      403 wrong role                         "authorization"
        -> get_current_organizer()  403 not an organizer · their profile

Authentication = proving WHO you are (401 when it fails: "log in again").
Authorization  = what you're ALLOWED to do (403: logging in again won't help).

Roles are checked against the DATABASE row loaded on every request, not a
claim inside the token, so promoting or disabling someone takes effect on
their very next request (see create_access_token in app/core/security.py).

Android analogy: the role checks are like a NavGraph guard that keeps
non-admins out of the admin screens, but enforced on the server, where a
modified app can't skip it. NEVER rely on the app hiding a button.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.core.exceptions import ForbiddenError, UnauthorizedError
from app.core.security import InvalidTokenError, decode_access_token
from app.models import Organizer, User, UserRole
from app.repositories import OrganizerRepository, UserRepository
from app.services import (
    AdminService,
    AuthService,
    BookingService,
    EventService,
    MeService,
    OrganizerEventService,
    OrganizerProfileService,
    SettingsService,
)

# "An AsyncSession, created by get_db()".
DbSession = Annotated[AsyncSession, Depends(get_db)]


async def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """
    Phase 7: the session FACTORY, not a session. For the live stream: it stays
    open for minutes or hours, and must not hold one database connection that
    whole time. It opens a short session for each read instead. (Tests swap
    this for the test database's factory.)
    """
    return SessionLocal


SessionFactory = Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)]

# Reads "Authorization: Bearer <token>". tokenUrl adds Swagger's "Authorize"
# button. auto_error=False: we raise OUR 401 (the one error shape).
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.api_v1_prefix}/auth/login", auto_error=False)

INVALID_TOKEN_MESSAGE = "Invalid or expired token. Please log in again."


async def get_current_user(
    db: DbSession,
    token: Annotated[str | None, Depends(oauth2_scheme)],
) -> User:
    """The bearer token -> the logged-in User. 401 / 403 as in SpendWise."""
    if token is None:
        raise UnauthorizedError("Not authenticated. Log in and send 'Authorization: Bearer <token>'.")

    try:
        user_id = decode_access_token(token)  # microseconds of CPU: fine on the loop
    except InvalidTokenError:
        raise UnauthorizedError(INVALID_TOKEN_MESSAGE)

    user = await UserRepository(db).get_by_id(user_id)
    if user is None:
        raise UnauthorizedError(INVALID_TOKEN_MESSAGE)
    if not user.is_active:
        raise ForbiddenError("This account is disabled.")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def get_optional_user(
    db: DbSession,
    token: Annotated[str | None, Depends(oauth2_scheme)],
) -> User | None:
    """
    PHASE 4: for PUBLIC endpoints that add per-user details when they can.

        no Authorization header  -> None (anonymous: same answer for everyone)
        a valid token            -> the User (isSaved / isBookmarked filled in)
        a BAD or expired token   -> 401, not anonymous

    Why 401 for a bad token instead of quietly treating it as anonymous? The
    app thinks it's logged in. Silently answering "nothing saved" would show
    a wrong screen; a 401 makes the app refresh its token (OkHttp Authenticator).
    """
    if token is None:
        return None
    return await get_current_user(db, token)


OptionalUser = Annotated[User | None, Depends(get_optional_user)]


def require_role(*allowed: UserRole) -> Callable[[User], Awaitable[User]]:
    """
    A dependency FACTORY: require_role(UserRole.ADMIN) returns a NEW
    dependency function that lets only admins through.

        AdminUser = Annotated[User, Depends(require_role(UserRole.ADMIN))]

    The outer function runs once at import time; the inner one runs on every
    request. (Kotlin: a function returning a lambda that captures `allowed`.)
    """

    async def check_role(user: CurrentUser) -> User:
        if user.role not in allowed:
            raise ForbiddenError("You don't have permission to do this.")
        return user

    return check_role


AdminUser = Annotated[User, Depends(require_role(UserRole.ADMIN))]
OrganizerUser = Annotated[User, Depends(require_role(UserRole.ORGANIZER))]


async def get_current_organizer(db: DbSession, user: OrganizerUser) -> Organizer:
    """
    The organizer profile the logged-in ORGANIZER manages. Services that act
    "as an organizer" receive THIS object, so they can only touch their own
    profile and (Phase 3) their own events.
    """
    organizer = await OrganizerRepository(db).get_by_user_id(user.id)
    if organizer is None:
        # Shouldn't happen: the admin service sets the role and creates the
        # profile in one transaction. A clear 403 if data was edited by hand.
        raise ForbiddenError("Your account has no organizer profile.")
    return organizer


CurrentOrganizer = Annotated[Organizer, Depends(get_current_organizer)]


# ------------------------------------------------------------------ services


async def get_event_service(db: DbSession, user: OptionalUser) -> EventService:
    return EventService(db, user)


async def get_me_service(db: DbSession, user: CurrentUser) -> MeService:
    return MeService(db, user)


async def get_booking_service(db: DbSession, user: CurrentUser) -> BookingService:
    return BookingService(db, user)


async def get_settings_service(db: DbSession, user: CurrentUser) -> SettingsService:
    return SettingsService(db, user)


async def get_auth_service(db: DbSession) -> AuthService:
    return AuthService(db)


async def get_admin_service(db: DbSession, admin: AdminUser) -> AdminService:
    return AdminService(db, admin)


async def get_organizer_profile_service(db: DbSession, organizer: CurrentOrganizer) -> OrganizerProfileService:
    return OrganizerProfileService(db, organizer)


async def get_organizer_event_service(db: DbSession, organizer: CurrentOrganizer) -> OrganizerEventService:
    return OrganizerEventService(db, organizer)


EventServiceDep = Annotated[EventService, Depends(get_event_service)]
AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
AdminServiceDep = Annotated[AdminService, Depends(get_admin_service)]
OrganizerProfileServiceDep = Annotated[OrganizerProfileService, Depends(get_organizer_profile_service)]
OrganizerEventServiceDep = Annotated[OrganizerEventService, Depends(get_organizer_event_service)]
MeServiceDep = Annotated[MeService, Depends(get_me_service)]
BookingServiceDep = Annotated[BookingService, Depends(get_booking_service)]
SettingsServiceDep = Annotated[SettingsService, Depends(get_settings_service)]
