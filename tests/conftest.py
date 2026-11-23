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
fine in Phase 1: our lifespan only disposes the app's engine at shutdown.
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
)

if settings.test_database_url is None:
    raise RuntimeError("Set TEST_DATABASE_URL in .env before running the tests.")

test_engine = create_db_engine(settings.test_database_url)
TestSessionLocal = async_sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)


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
async def clean_tables():
    """After EVERY test: remove all rows."""
    yield
    async with test_engine.begin() as connection:
        await connection.execute(text("TRUNCATE organizers, events, ticket_types, schedule_sessions CASCADE"))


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
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as test_client:
        yield test_client
    app.dependency_overrides.clear()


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
        event = Event(organizer_id=organizer.id, **values)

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
