"""
The logged-in ORGANIZER's own tools (under /api/v1). 403 for other roles.

    GET   /organizer/profile      my organizer profile
    PATCH /organizer/profile      edit name / bio / avatar

Singular "/organizer" = "me, as an organizer" (like /auth/me), next to the
public, plural "/organizers/{id}". No id in the URL: the profile comes from
the token, so nobody can edit someone else's profile by changing a number.
Phase 3: the organizer's events are in organizer_events.py (/organizer/events).
Phase 5: POST /organizer/check-in (the door scanner).
"""

from fastapi import APIRouter

from app.api.deps import OrganizerEventServiceDep, OrganizerProfileServiceDep
from app.schemas import CheckInRequest, CheckInResponse, OrganizerProfileResponse, OrganizerProfileUpdate

router = APIRouter(prefix="/organizer", tags=["Organizer (me)"])


@router.get("/profile", response_model=OrganizerProfileResponse)
async def get_my_profile(service: OrganizerProfileServiceDep):
    return service.get_profile()


@router.patch("/profile", response_model=OrganizerProfileResponse)
async def update_my_profile(profile_in: OrganizerProfileUpdate, service: OrganizerProfileServiceDep):
    """**409** if the new name belongs to another organizer."""
    return await service.update_profile(profile_in)


@router.post("/check-in", response_model=CheckInResponse)
async def check_in(body: CheckInRequest, service: OrganizerEventServiceDep):
    """
    Phase 5: scan a ticket's QR code at the door. Opens 2 hours before the start.
    Scanning again is **200** with `alreadyCheckedIn: true`. **404** unknown code
    or another organizer's event · **409** cancelled ticket/event, too early, or over.
    """
    return await service.check_in(body.code)
