"""
Refresh tokens: SpendWise's tests, made async, plus one SpendWise couldn't
write: two refreshes truly AT THE SAME TIME (asyncio.gather), proving the row lock.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.core.security import hash_refresh_token
from app.models import RefreshToken
from app.repositories import RefreshTokenRepository
from tests.conftest import TestSessionLocal, bearer, create_user, login

REFRESH = "/api/v1/auth/refresh"
LOGOUT = "/api/v1/auth/logout"
ME = "/api/v1/auth/me"


async def refresh(client, refresh_token: str):
    return await client.post(REFRESH, json={"refresh_token": refresh_token})


async def test_login_returns_both_tokens_and_stores_only_the_hash(client):
    await create_user("ali@example.com")

    tokens = await login(client, "ali@example.com")

    assert tokens["expires_in"] == 3600
    assert tokens["refresh_expires_in"] == 30 * 24 * 3600
    async with TestSessionLocal() as session:
        stored = (await session.scalars(select(RefreshToken))).all()
    assert len(stored) == 1
    assert stored[0].token_hash == hash_refresh_token(tokens["refresh_token"])


async def test_refresh_rotates(client):
    await create_user("ali@example.com")
    first = await login(client, "ali@example.com")

    response = await refresh(client, first["refresh_token"])

    assert response.status_code == 200
    second = response.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert (await client.get(ME, headers=bearer(second))).status_code == 200


async def test_reuse_revokes_the_whole_login(client):
    await create_user("ali@example.com")
    first = await login(client, "ali@example.com")
    second = (await refresh(client, first["refresh_token"])).json()

    replay = await refresh(client, first["refresh_token"])
    after = await refresh(client, second["refresh_token"])

    assert replay.status_code == 401
    assert after.status_code == 401


async def test_two_refreshes_at_the_same_moment(client, monkeypatch):
    """
    The race the Android app's synchronized Authenticator avoids. Both
    requests carry the SAME token at the same instant:
      - the first locks the row (FOR UPDATE), rotates, commits -> 200
      - the second waited on the lock, then sees the token already used -> REUSE -> 401
    and reuse revokes the family, so even the winner's new token is dead.

    FORCING THE RACE (added in Phase 3): without help, the two requests
    barely overlap in-process, and this test PASSED 5/5 WITH THE LOCK REMOVED,
    so it proved nothing. A 0.2 s pause after reading the token row (a slow
    request) makes both read it before either commits. Now, without the lock,
    both get 200 and the test fails; with the lock, the second read waits.
    """
    original = RefreshTokenRepository.get_by_hash_for_update

    async def slow_get(self, token_hash):
        token = await original(self, token_hash)
        await asyncio.sleep(0.2)
        return token

    await create_user("ali@example.com")
    tokens = await login(client, "ali@example.com")
    monkeypatch.setattr(RefreshTokenRepository, "get_by_hash_for_update", slow_get)

    responses = await asyncio.gather(
        refresh(client, tokens["refresh_token"]),
        refresh(client, tokens["refresh_token"]),
    )

    assert sorted(r.status_code for r in responses) == [200, 401]
    winner = next(r for r in responses if r.status_code == 200).json()
    assert (await refresh(client, winner["refresh_token"])).status_code == 401


async def test_other_devices_are_not_affected(client):
    await create_user("ali@example.com")
    phone = await login(client, "ali@example.com")
    tablet = await login(client, "ali@example.com")

    await refresh(client, phone["refresh_token"])
    await refresh(client, phone["refresh_token"])  # reuse on the phone

    assert (await refresh(client, tablet["refresh_token"])).status_code == 200


async def test_expired_and_unknown_tokens_are_401(client):
    await create_user("ali@example.com")
    tokens = await login(client, "ali@example.com")
    async with TestSessionLocal() as session:
        await session.execute(update(RefreshToken).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await session.commit()

    assert (await refresh(client, tokens["refresh_token"])).status_code == 401
    unknown = await refresh(client, "not-a-real-token")
    assert unknown.status_code == 401
    assert unknown.json()["detail"] == "Your session has ended. Please log in again."


async def test_logout_revokes_and_is_always_204(client):
    await create_user("ali@example.com")
    tokens = await login(client, "ali@example.com")

    assert (await client.post(LOGOUT, json={"refresh_token": tokens["refresh_token"]})).status_code == 204
    assert (await refresh(client, tokens["refresh_token"])).status_code == 401
    assert (await client.post(LOGOUT, json={"refresh_token": "whatever"})).status_code == 204
