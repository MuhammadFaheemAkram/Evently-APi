"""GET / PATCH /api/v1/settings (Phase 7): the settings the server acts on."""

from typing import Annotated

from pydantic import ConfigDict, Field, StringConstraints

from app.schemas.common import CamelModel


class SettingsResponse(CamelModel):
    notifications_enabled: bool
    reminder_minutes_before: int
    preferred_city: str | None


class SettingsUpdate(CamelModel):
    """Only the fields sent change. `preferredCity: null` clears it."""

    model_config = ConfigDict(extra="forbid")

    notifications_enabled: bool | None = None
    reminder_minutes_before: int | None = Field(default=None, ge=5, le=1440, description="5 minutes to 1 day.")
    preferred_city: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] | None = None
