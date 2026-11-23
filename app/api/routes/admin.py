"""
Admin endpoints (under /api/v1), ADMIN role only (403 for everyone else):

    POST  /admin/organizers       make a registered user an organizer (profile + role)
    PATCH /admin/users/{id}       enable / disable an account

The first admin is created on the server with:
    python -m scripts.create_admin --email you@example.com --name "Your Name"
There is deliberately NO endpoint that can create an admin.
"""

import uuid

from fastapi import APIRouter, status

from app.api.deps import AdminServiceDep
from app.schemas import AdminUserUpdate, OrganizerCreate, OrganizerProfileResponse, UserResponse

router = APIRouter(prefix="/admin", tags=["Admin"])


@router.post("/organizers", response_model=OrganizerProfileResponse, status_code=status.HTTP_201_CREATED)
async def create_organizer(organizer_in: OrganizerCreate, service: AdminServiceDep):
    """
    Give an existing user (`userEmail`) an organizer profile; their role becomes ORGANIZER.
    **404** unknown email · **409** they already have a profile, or the name is taken.
    """
    return await service.create_organizer(organizer_in)


@router.patch("/users/{user_id}", response_model=UserResponse)
async def update_user(user_id: uuid.UUID, user_in: AdminUserUpdate, service: AdminServiceDep):
    """
    `{"isActive": false}` disables an account: every request with its tokens
    answers 403 from the next request on (and refresh answers 403).
    """
    return await service.set_user_active(user_id, user_in.is_active)
