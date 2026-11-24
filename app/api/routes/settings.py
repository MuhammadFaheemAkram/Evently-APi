"""
GET / PATCH /api/v1/settings (Phase 7), any logged-in user.

    notificationsEnabled    false = no pushes (the worker skips them)
    reminderMinutesBefore   5-1440; changing it also moves reminders already queued
    preferredCity           the Discover screen's default city (stored for the app)

Theme / dynamic colour stay on the phone (DataStore), as in SpendWise.
"""

from fastapi import APIRouter

from app.api.deps import SettingsServiceDep
from app.schemas.settings import SettingsResponse, SettingsUpdate

router = APIRouter(prefix="/settings", tags=["Settings"])


@router.get("", response_model=SettingsResponse)
async def get_settings(service: SettingsServiceDep):
    return service.get()


@router.patch("", response_model=SettingsResponse)
async def update_settings(body: SettingsUpdate, service: SettingsServiceDep):
    return await service.update(body)
