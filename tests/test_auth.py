"""Tests for registration, login and the current user (Phase 2)."""

import asyncio

from app.models import User
from tests.conftest import TEST_PASSWORD, TestSessionLocal, bearer, create_user, login, make_client

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"


async def register(client, email="sara@example.com", **extra):
    body = {"email": email, "password": TEST_PASSWORD, "fullName": "Sara Ahmed"} | extra
    return await client.post(REGISTER, json=body)


async def test_register_creates_an_attendee(client):
    response = await register(client, email="  Sara@Example.COM ", timeZone="Asia/Karachi")

    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "sara@example.com"
    assert body["role"] == "ATTENDEE"
    assert body["timeZone"] == "Asia/Karachi"
    assert body["avatarUrl"] is None
    assert "createdAt" in body
    assert "password" not in response.text and "hashed" not in response.text


async def test_nobody_can_register_as_admin(client):
    """Mass assignment: a `role` field is REJECTED, not silently ignored."""
    response = await register(client, role="ADMIN")

    assert response.status_code == 422
    assert response.json()["errors"][0]["field"] == "role"


async def test_duplicate_email_is_409(client):
    await register(client)

    response = await register(client, email="SARA@example.com")

    assert response.status_code == 409
    assert response.json()["code"] == "CONFLICT"


async def test_two_registrations_at_the_same_moment(client):
    """
    Both requests pass the "email free?" check before either commits; the
    UNIQUE constraint stops the second INSERT -> one 201, one 409, never two users.
    """
    responses = await asyncio.gather(register(client), register(client))

    assert sorted(r.status_code for r in responses) == [201, 409]


async def test_validation(client):
    assert (await register(client, password="short")).status_code == 422
    assert (await register(client, email="not-an-email")).status_code == 422
    response = await register(client, timeZone="Mars/Olympus")
    assert response.status_code == 422
    assert "IANA" in response.json()["errors"][0]["message"]


async def test_login_and_me(client):
    await register(client)

    tokens = await login(client, "sara@example.com")
    response = await client.get(ME, headers=bearer(tokens))

    assert tokens["token_type"] == "bearer"
    assert response.status_code == 200
    assert response.json()["fullName"] == "Sara Ahmed"


async def test_wrong_password_and_unknown_email_look_the_same(client):
    await register(client)

    wrong = await client.post(LOGIN, data={"username": "sara@example.com", "password": "wrong-password"})
    unknown = await client.post(LOGIN, data={"username": "nobody@example.com", "password": TEST_PASSWORD})

    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["detail"] == unknown.json()["detail"] == "Incorrect email or password."


async def test_me_needs_a_valid_token(client):
    assert (await client.get(ME)).status_code == 401
    bad = await client.get(ME, headers={"Authorization": "Bearer not-a-jwt"})
    assert bad.status_code == 401
    assert bad.headers["WWW-Authenticate"] == "Bearer"


async def test_update_profile(attendee_client):
    response = await attendee_client.patch(
        ME, json={"fullName": "Alex M.", "avatarUrl": "https://example.com/me.png", "timeZone": "Europe/London"}
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["fullName"], body["avatarUrl"], body["timeZone"]) == (
        "Alex M.",
        "https://example.com/me.png",
        "Europe/London",
    )

    cleared = await attendee_client.patch(ME, json={"avatarUrl": None})
    assert cleared.json()["avatarUrl"] is None
    assert cleared.json()["fullName"] == "Alex M."  # untouched


async def test_profile_update_cannot_change_the_role(attendee_client):
    response = await attendee_client.patch(ME, json={"role": "ORGANIZER"})

    assert response.status_code == 422


async def test_a_disabled_user_gets_403(client):
    user = await create_user("gone@example.com")
    tokens = await login(client, "gone@example.com")

    async with TestSessionLocal() as session:
        stored = await session.get(User, user.id)
        stored.is_active = False
        await session.commit()

    async with make_client(bearer(tokens)) as disabled:
        response = await disabled.get(ME)

    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"
