"""
Tests for the error format (carried over from SpendWise), the new 503, and
the async rules from app/models/event.py and app/core/database.py, proved
instead of just promised.
"""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import get_event_service
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models import Event


async def test_unknown_url_uses_the_error_shape(client):
    response = await client.get("/api/v1/nothing-here", headers={"X-Request-ID": "my-id-123"})

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found", "code": "NOT_FOUND", "requestId": "my-id-123"}
    assert response.headers["X-Request-ID"] == "my-id-123"


async def test_wrong_method_is_405(client):
    response = await client.post("/api/v1/events")

    assert response.status_code == 405
    assert response.json()["code"] == "METHOD_NOT_ALLOWED"


async def test_a_crash_is_a_safe_500(client):
    async def broken_service():
        raise RuntimeError("secret internal detail")

    app.dependency_overrides[get_event_service] = broken_service

    response = await client.get("/api/v1/events")

    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"
    assert "secret" not in response.text


async def test_no_free_connection_is_a_503_with_retry_after(client):
    """
    A REAL pool timeout: a pool of ONE connection, already taken, and a
    0.3 s timeout. The request waits for a connection, gives up, and the
    client gets 503 + Retry-After instead of hanging or a 500.
    """
    tiny_engine = create_async_engine(
        settings.test_database_url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.3,
    )
    TinySession = async_sessionmaker(bind=tiny_engine, expire_on_commit=False)

    async def get_db_from_tiny_pool():
        async with TinySession() as session:
            yield session

    app.dependency_overrides[get_db] = get_db_from_tiny_pool
    try:
        async with tiny_engine.connect() as busy:  # takes the only connection
            await busy.exec_driver_sql("SELECT 1")
            response = await client.get("/api/v1/events")
    finally:
        await tiny_engine.dispose()

    assert response.status_code == 503
    assert response.json()["code"] == "SERVER_BUSY"
    assert response.headers["Retry-After"] == "2"


async def test_lazy_loading_raises_a_clear_error(db, make_event):
    """
    lazy="raise" (app/models/event.py): reading a relationship that the query
    didn't load fails at once with a clear message, instead of a hidden
    SELECT (sync) or a confusing MissingGreenlet (async).
    """
    await make_event()
    db.expunge_all()  # forget the objects make_event created, like a fresh request

    event = (await db.scalars(select(Event))).one()  # no .options(...): organizer NOT loaded

    with pytest.raises(InvalidRequestError, match="lazy='raise'"):
        _ = event.organizer
