"""
Roles (Phase 2): who may call the admin and organizer endpoints.

The matrix this file proves:

                        anonymous  attendee  organizer  admin
  POST /admin/...          401       403       403       ✅
  /organizer/profile       401       403       ✅        403
"""

import uuid

from sqlalchemy import select

from app.models import User, UserRole
from tests.conftest import TestSessionLocal, bearer, create_user, login, make_client

ADMIN_ORGANIZERS = "/api/v1/admin/organizers"
PROFILE = "/api/v1/organizer/profile"


async def test_admin_endpoints_by_role(client, attendee_client, organizer_client, admin_client):
    body = {"userEmail": "attendee@example.com", "name": "New Org"}

    assert (await client.post(ADMIN_ORGANIZERS, json=body)).status_code == 401
    assert (await attendee_client.post(ADMIN_ORGANIZERS, json=body)).status_code == 403
    assert (await organizer_client.post(ADMIN_ORGANIZERS, json=body)).status_code == 403
    assert (await admin_client.post(ADMIN_ORGANIZERS, json=body)).status_code == 201


async def test_organizer_endpoints_by_role(client, attendee_client, organizer_client, admin_client):
    assert (await client.get(PROFILE)).status_code == 401
    assert (await attendee_client.get(PROFILE)).status_code == 403
    assert (await admin_client.get(PROFILE)).status_code == 403
    response = await organizer_client.get(PROFILE)
    assert response.status_code == 200
    assert response.json()["name"] == "Test Organizer"


async def test_admin_makes_a_user_an_organizer(client, admin_client):
    await create_user("sara@example.com")
    tokens = await login(client, "sara@example.com")

    response = await admin_client.post(
        ADMIN_ORGANIZERS,
        json={"userEmail": "SARA@example.com", "name": "Sara's Workshops", "bio": "Hands-on design workshops."},
    )

    assert response.status_code == 201
    organizer = response.json()
    assert organizer["name"] == "Sara's Workshops"

    # The SAME token now works on organizer endpoints: the role is read from
    # the database on every request, not from the token.
    async with make_client(bearer(tokens)) as sara:
        assert (await sara.get("/api/v1/auth/me")).json()["role"] == "ORGANIZER"
        assert (await sara.get(PROFILE)).json()["id"] == organizer["id"]

    # The new organizer is public right away.
    assert (await client.get(f"/api/v1/organizers/{organizer['id']}")).status_code == 200


async def test_create_organizer_errors(admin_client, organizer_client):
    unknown = await admin_client.post(ADMIN_ORGANIZERS, json={"userEmail": "nobody@example.com", "name": "X"})
    already = await admin_client.post(ADMIN_ORGANIZERS, json={"userEmail": "organizer@example.com", "name": "Y"})
    await create_user("free@example.com")
    taken_name = await admin_client.post(ADMIN_ORGANIZERS, json={"userEmail": "free@example.com", "name": "test organizer"})
    an_admin = await admin_client.post(ADMIN_ORGANIZERS, json={"userEmail": "admin@example.com", "name": "Z"})

    assert unknown.status_code == 404
    assert already.status_code == 409
    assert taken_name.status_code == 409
    assert an_admin.status_code == 422


async def test_organizer_edits_own_profile(organizer_client, admin_client):
    response = await organizer_client.patch(PROFILE, json={"bio": "New bio.", "avatarUrl": "https://example.com/a.png"})

    assert response.status_code == 200
    assert (response.json()["bio"], response.json()["avatarUrl"]) == ("New bio.", "https://example.com/a.png")

    # Changing only the capitals of your own name is fine...
    assert (await organizer_client.patch(PROFILE, json={"name": "TEST ORGANIZER"})).status_code == 200
    # ...taking another organizer's name is not.
    await create_user("other@example.com")
    await admin_client.post(ADMIN_ORGANIZERS, json={"userEmail": "other@example.com", "name": "Other Org"})
    assert (await organizer_client.patch(PROFILE, json={"name": "other org"})).status_code == 409


async def test_admin_disables_and_enables_a_user(client, admin_client):
    user = await create_user("sara@example.com")
    tokens = await login(client, "sara@example.com")

    disabled = await admin_client.patch(f"/api/v1/admin/users/{user.id}", json={"isActive": False})
    assert disabled.status_code == 200
    assert disabled.json()["isActive"] is False

    async with make_client(bearer(tokens)) as sara:
        assert (await sara.get("/api/v1/auth/me")).status_code == 403
        # Refresh is refused too: a disabled user can't stay logged in.
        refreshed = await sara.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        assert refreshed.status_code == 403

        await admin_client.patch(f"/api/v1/admin/users/{user.id}", json={"isActive": True})
        assert (await sara.get("/api/v1/auth/me")).status_code == 200


async def test_admin_cannot_disable_themselves_or_unknown_users(admin_client):
    async with TestSessionLocal() as session:
        admin = await session.scalar(select(User).where(User.role == UserRole.ADMIN))

    assert (await admin_client.patch(f"/api/v1/admin/users/{admin.id}", json={"isActive": False})).status_code == 422
    assert (await admin_client.patch(f"/api/v1/admin/users/{uuid.uuid4()}", json={"isActive": False})).status_code == 404
