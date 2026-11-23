"""
The logged-in ORGANIZER's own tools (under /api/v1). 403 for other roles.

    GET   /organizer/profile      my organizer profile
    PATCH /organizer/profile      edit name / bio / avatar

Singular "/organizer" = "me, as an organizer" (like /auth/me), next to the
public, plural "/organizers/{id}". No id in the URL: the profile comes from
the token, so nobody can edit someone else's profile by changing a number.
Phase 3: the organizer's events are in organizer_events.py (/organizer/events).
"""

from fastapi import APIRouter

from app.api.deps import OrganizerProfileServiceDep
from app.schemas import OrganizerProfileResponse, OrganizerProfileUpdate

router = APIRouter(prefix="/organizer", tags=["Organizer (me)"])


@router.get("/profile", response_model=OrganizerProfileResponse)
async def get_my_profile(service: OrganizerProfileServiceDep):
    return service.get_profile()


@router.patch("/profile", response_model=OrganizerProfileResponse)
async def update_my_profile(profile_in: OrganizerProfileUpdate, service: OrganizerProfileServiceDep):
    """**409** if the new name belongs to another organizer."""
    return await service.update_profile(profile_in)
