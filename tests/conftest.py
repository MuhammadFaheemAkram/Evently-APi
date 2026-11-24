"""
Shared test setup (pytest fixtures), the async version of SpendWise's.

Same strategy:
  - a SEPARATE test database (TEST_DATABASE_URL), never your real data
  - tables created once from the models, emptied after every test
  - the app's get_db dependency swapped for one using the test database

What changes for async:

  SpendWise                          Evently
  ---------------------------------  ---------------------------------------------
  TestClient(app)                    httpx.AsyncClient(transport=ASGITransport(app))
  def test_x(client):                async def test_x(client):
      client.get("/events")              await client.get("/events")
  Base.metadata.create_all(engine)   await connection.run_sync(Base.metadata.create_all)

WHY NOT TestClient? TestClient runs the async app in a background thread
with its own event loop, so the test itself stays sync. That hides the
async code, and the app and the test can't share one loop. AsyncClient sends
requests straight into the app on the TEST's loop: no network, no thread,
and the tests can fire requests AT THE SAME TIME (asyncio.gather), which
Phase 1's lab tests and Phase 5's overselling tests need.

NOTE: ASGITransport doesn't run the app's lifespan (startup/shutdown). That's
fine: our lifespan only disposes the app's engine at shutdown.

PHASE 2 - logged-in clients, one per role:
  client            anonymous
  attendee_client   attendee@example.com   (role ATTENDEE)
  organizer_client  organizer@example.com  (role ORGANIZER, manages "Test Organizer")
  admin_client      admin@example.com      (role ADMIN)
Users are inserted straight into the database (registering an organizer or
admin through the API is impossible on purpose), then log in through the API.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings

# The lab router is registered only when LAB_ENABLED is true, and main.py
# reads the setting at IMPORT time, so switch it on BEFORE importing the app.
settings.lab_enabled = True

from app.core.database import create_db_engine, get_db  # noqa: E402
from app.core.push import PushClient, create_push_http_client  # noqa: E402
import app.core.rate_limit as rate_limit_module  # noqa: E402  (an alias: the name `app` is the FastAPI app here)
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.fakes.push_provider import create_push_provider  # noqa: E402
from app.services.notification_worker import NotificationWorker, WorkerSettings  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Base,
    Event,
    EventCategory,
    EventStatus,
    LocationType,
    Organizer,
    ScheduleSession,
    TicketKind,
    TicketType,
    User,
    UserRole,
)

if settings.test_database_url is None:
    raise RuntimeError("Set TEST_DATABASE_URL in .env before running the tests.")

test_engine = create_db_engine(settings.test_database_url)
TestSessionLocal = async_sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)

TEST_PASSWORD = "a-long-test-password"
# Argon2 is slow on purpose (~40 ms). Hash the test password ONCE per run
# instead of once per test user.
_test_password_hash: str | None = None


async def test_password_hash() -> str:
    global _test_password_hash
    if _test_password_hash is None:
        _test_password_hash = await hash_password(TEST_PASSWORD)
    return _test_password_hash


@pytest.fixture(scope="session", autouse=True)
async def create_test_tables():
    """
    Once per test run: fresh tables built from the models.
    create_all() is SYNC code (it walks the models and emits DDL), so it goes
    through run_sync(), the same bridge Alembic's async env.py uses.
    """
    async with test_engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
    await test_engine.dispose()


@pytest.fixture(autouse=True)
def frozen_rate_limit_clock(monkeypatch):
    """
    Phase 7: the rate limiter counts per MINUTE. Tests that make several
    attempts must not cross the turn of a minute halfway (the counter would
    restart), so its clock is frozen at mid-minute for every test.
    """
    monkeypatch.setattr(rate_limit_module, "utc_now", lambda: datetime(2026, 11, 25, 12, 0, 30, tzinfo=UTC))


@pytest.fixture(autouse=True)
async def clean_tables():
    """After EVERY test: remove all rows."""
    yield
    async with test_engine.begin() as connection:
        await connection.execute(text(
                "TRUNCATE users, refresh_tokens, organizers, events, ticket_types, schedule_sessions, "
                "saved_events, session_bookmarks, tickets, idempotency_keys, notifications, "
                "rate_limit_counters CASCADE"
            ))


async def override_get_db():
    """Same as app.core.database.get_db, but connected to the TEST database."""
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    """
    Calls the app in memory. raise_app_exceptions=False: when the app crashes,
    give us the 500 response (as a real client would get) instead of
    re-raising the error inside the test.
    """
    app.dependency_overrides[get_db] = override_get_db
    async with make_client() as test_client:
        yield test_client
    app.dependency_overrides.clear()


def make_client(headers: dict | None = None) -> AsyncClient:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://test", headers=headers)


async def create_user(email: str, role: UserRole = UserRole.ATTENDEE, full_name: str = "Test User") -> User:
    """Insert a user directly (any role), with TEST_PASSWORD."""
    async with TestSessionLocal() as session:
        user = User(email=email, full_name=full_name, hashed_password=await test_password_hash(), role=role)
        session.add(user)
        await session.commit()
        return user


async def login(client: AsyncClient, email: str) -> dict:
    """Log in through the API; returns the token response."""
    response = await client.post("/api/v1/auth/login", data={"username": email, "password": TEST_PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()


async def make_users(count: int, prefix: str = "fan") -> list[dict]:
    """Insert `count` users; return the Authorization header for each."""
    password_hash = await test_password_hash()
    users = []
    async with TestSessionLocal() as session:
        for number in range(count):
            user = User(email=f"{prefix}{number}@example.com", full_name=f"Fan {number}", hashed_password=password_hash)
            session.add(user)
            users.append(user)
        await session.commit()
    headers = []
    for user in users:
        headers.append({"Authorization": f"Bearer {create_access_token(user.id)}"})
    return headers


def bearer(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


@pytest.fixture
async def attendee_client(client):
    await create_user("attendee@example.com", full_name="Alex Attendee")
    tokens = await login(client, "attendee@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


@pytest.fixture
async def organizer_client(client):
    """An ORGANIZER who manages the organizer profile "Test Organizer"."""
    user = await create_user("organizer@example.com", role=UserRole.ORGANIZER, full_name="Olivia Organizer")
    async with TestSessionLocal() as session:
        session.add(Organizer(name="Test Organizer", bio="We run test events.", user_id=user.id))
        await session.commit()
    tokens = await login(client, "organizer@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


@pytest.fixture
async def admin_client(client):
    await create_user("admin@example.com", role=UserRole.ADMIN, full_name="Ada Admin")
    tokens = await login(client, "admin@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


@pytest.fixture
async def db():
    """A session on the test database, for tests that insert data directly."""
    async with TestSessionLocal() as session:
        yield session


# --- Test data -------------------------------------------------------------
# Phase 1 has no "create event" endpoint yet (organizers get one in Phase 3),
# so tests insert rows straight into the test database.


@pytest.fixture
def make_organizer(db: AsyncSession):
    async def _make_organizer(name: str = "Mobile Craft Guild", **overrides) -> Organizer:
        organizer = Organizer(name=name, bio=overrides.pop("bio", "Android meetups."), **overrides)
        db.add(organizer)
        await db.commit()
        return organizer

    return _make_organizer


@pytest.fixture
def make_event(db: AsyncSession, make_organizer):
    """
    Factory: `event = await make_event(title="Android Night", starts_in=timedelta(days=3))`.
    Defaults: a PUBLISHED, OFFLINE TECHNOLOGY event in San Francisco, starting
    in 2 days, 3 hours long, with one FREE ticket type (100 seats, 40 sold).
    """

    async def _make_event(
        title: str = "Android Builders Connect",
        organizer: Organizer | None = None,
        starts_in: timedelta = timedelta(days=2),
        hours: int = 3,
        tickets: list[tuple[TicketKind, str, int, int]] | None = None,
        sessions: int = 0,
        **overrides,
    ) -> Event:
        if organizer is None:
            organizer = await make_organizer()
        starts_at = datetime.now(UTC).replace(microsecond=0) + starts_in
        values = {
            "title": title,
            "description": "An evening of Kotlin and Compose.",
            "category": EventCategory.TECHNOLOGY,
            "status": EventStatus.PUBLISHED,
            "starts_at": starts_at,
            "ends_at": starts_at + timedelta(hours=hours),
            "location_type": LocationType.OFFLINE,
            "venue_name": "Innovation Hub",
            "address": "88 Market Street",
            "city": "San Francisco",
            "is_featured": False,
        }
        values.update(overrides)
        # Phase 3: the database requires the timestamp that matches the status
        # (CHECK published_has_published_at / cancelled_has_cancelled_at).
        now = datetime.now(UTC)
        if values["status"] in (EventStatus.PUBLISHED, EventStatus.CANCELLED):
            values.setdefault("published_at", now)
        if values["status"] == EventStatus.CANCELLED:
            values.setdefault("cancelled_at", now)
        event = Event(organizer_id=organizer.id, organizer_name=organizer.name, **values)

        if tickets is None:
            tickets = [(TicketKind.FREE, "0.00", 100, 40)]
        for kind, price, capacity, sold in tickets:
            event.ticket_types.append(TicketType(kind=kind, price=Decimal(price), capacity=capacity, sold=sold))
        for number in range(sessions):
            session_start = starts_at + timedelta(minutes=45 * number)
            event.sessions.append(
                ScheduleSession(
                    title=f"Session {number + 1}",
                    speaker_name="Maya Chen",
                    starts_at=session_start,
                    ends_at=session_start + timedelta(minutes=30),
                )
            )

        db.add(event)
        await db.commit()
        return event

    return _make_event


# --- Phase 6: a notification worker talking to a fresh, in-memory fake push provider


@pytest.fixture
async def make_worker():
    """
    Factory: make_worker(latency=0.0, failure_rate=0.0, provider=None, **worker_settings)
    -> (worker, provider_state). Pass `provider=` to let several workers share
    ONE provider. Every HTTP client is closed after the test.
    """
    clients = []

    def _make_worker(latency: float = 0.0, failure_rate: float = 0.0, provider=None, **overrides):
        if provider is None:
            provider = create_push_provider(latency_seconds=latency, failure_rate=failure_rate, seed=7)
        http = create_push_http_client("http://push.test", 5.0, transport=ASGITransport(app=provider))
        clients.append(http)
        worker_settings = WorkerSettings(retry_base_seconds=0.01, poll_seconds=0.05)
        for name, value in overrides.items():
            setattr(worker_settings, name, value)
        return NotificationWorker(TestSessionLocal, PushClient(http), worker_settings), provider.state.push

    yield _make_worker
    for client in clients:
        await client.aclose()
