"""
Request / response shapes for accounts, login, roles and organizer profiles (Phase 2).
"""

import uuid
from datetime import datetime
from typing import Annotated
from zoneinfo import available_timezones

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, EmailStr, Field, StringConstraints

from app.models import UserRole
from app.schemas.common import CamelModel


def normalize_email(value: object) -> object:
    """'  Ali@Example.COM ' -> 'ali@example.com', so emails compare reliably."""
    if isinstance(value, str):
        return value.strip().lower()
    return value


# Loaded once: the set of IANA names this Python knows ("Asia/Karachi", ...).
KNOWN_TIME_ZONES = available_timezones()


def check_time_zone(value: str) -> str:
    if value not in KNOWN_TIME_ZONES:
        raise ValueError("Unknown time zone. Use an IANA name such as Asia/Karachi or Europe/London")
    return value


Email = Annotated[EmailStr, BeforeValidator(normalize_email)]
# At least 8, at most 128 characters: a 10 MB "password" would make the
# (deliberately slow) hasher burn CPU, a cheap denial-of-service.
Password = Annotated[str, StringConstraints(min_length=8, max_length=128)]
FullName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Url = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500, pattern=r"^https?://")]
TimeZoneName = Annotated[str, StringConstraints(strip_whitespace=True, max_length=64), AfterValidator(check_time_zone)]


class UserRegister(CamelModel):
    """
    Body of POST /auth/register.

    extra="forbid" is a SECURITY rule here, not tidiness: a client sending
    {"role": "ADMIN", ...} gets 422 instead of the field being silently
    ignored. Nothing a client sends can ever choose a role (the classic
    "mass assignment" bug: copying request fields straight onto a model).
    """

    model_config = ConfigDict(extra="forbid")

    email: Email = Field(examples=["sara@example.com"])
    password: Password = Field(examples=["a-long-secret-phrase"])
    full_name: FullName = Field(examples=["Sara Ahmed"])
    time_zone: TimeZoneName = Field(default="UTC", examples=["Asia/Karachi"])


class UserUpdate(CamelModel):
    """Body of PATCH /auth/me: the Profile screen. Only the fields sent change."""

    model_config = ConfigDict(extra="forbid")  # no role, no email, no password here

    full_name: FullName | None = None
    avatar_url: Url | None = None
    time_zone: TimeZoneName | None = None


class UserResponse(CamelModel):
    """A user as returned by the API. NO password hash, ever."""

    id: uuid.UUID
    email: str
    full_name: str
    avatar_url: str | None
    role: UserRole
    is_active: bool
    time_zone: str
    created_at: datetime


class TokenResponse(BaseModel):
    """
    POST /auth/login and POST /auth/refresh, as in SpendWise. snake_case
    (not camelCase) because the OAuth2 standard names these fields.
    """

    access_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_token: str
    refresh_expires_in: int


class RefreshRequest(BaseModel):
    """Body of POST /auth/refresh and POST /auth/logout: {"refresh_token": "..."}."""

    refresh_token: str = Field(min_length=1, max_length=200)


# ------------------------------------------------------------------ admin


class OrganizerCreate(CamelModel):
    """
    Body of POST /admin/organizers: give an existing user an organizer profile.
    The user's role becomes ORGANIZER in the same transaction.
    """

    model_config = ConfigDict(extra="forbid")

    user_email: Email = Field(examples=["sara@example.com"])
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    bio: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    avatar_url: Url | None = None


class OrganizerProfileUpdate(CamelModel):
    """Body of PATCH /organizer/profile (the organizer edits their own profile)."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] | None = None
    bio: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None
    avatar_url: Url | None = None


class OrganizerProfileResponse(CamelModel):
    """The organizer's own view of their profile (includes the linked login)."""

    id: uuid.UUID
    name: str
    bio: str
    avatar_url: str | None
    user_id: uuid.UUID | None


class AdminUserUpdate(CamelModel):
    """Body of PATCH /admin/users/{id}: enable or disable an account."""

    model_config = ConfigDict(extra="forbid")

    is_active: bool
