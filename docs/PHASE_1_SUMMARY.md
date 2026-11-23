# Phase 1: Async Foundation, Events (Read-Only) and the Sync-vs-Async Lab

## Phase Goal

Build the Evently API's foundation the **async** way and show, with measurements, what async changes compared with SpendWise's sync code:
- `async def` endpoints;
- SQLAlchemy `AsyncSession` on the asyncpg driver;
- async migrations;
- async tests.

Serve the first real data: published events, their ticket types and agenda, and organizer profiles.

Decisions confirmed before starting (the roadmap's open questions):
- asyncpg as the driver;
- full organizer endpoints later (Phase 3);
- keep the phase order.

## What Was Implemented

**Project and database**
- Same layout as SpendWise: `app/core`, `models`, `schemas`, `repositories`, `services`, `api/routes`.
- PostgreSQL role `evently_api_user`, databases `evently_db` and `evently_test_db`. Port **8002**.
- Python 3.15. Pinned `requirements.txt` / `requirements-dev.txt`.

**Async core**
- `create_async_engine` + asyncpg, `async_sessionmaker(expire_on_commit=False)`, and an async `get_db()`.
- Every connection is in UTC: asyncpg takes `server_settings`, where psycopg took `options`.
- Async exception handlers, plus a new **503 `SERVER_BUSY` + `Retry-After`** when no database connection frees up within `pool_timeout`.
- Carried over from SpendWise: the error shape, request IDs and logging. The notes now explain why a ContextVar is *required* in async code.

**Tables** (one migration, created with the async Alembic template)
- `organizers`.
- `events`:
  - status `DRAFT`/`PUBLISHED`/`CANCELLED`;
  - 8 categories;
  - location type;
  - `CHECK ends_at > starts_at`;
  - a **partial index** on `starts_at` for published events only.
- `ticket_types`:
  - price `NUMERIC(10,2)`, capacity, and **`sold` stored on purpose**;
  - `CHECK sold <= capacity`, `CHECK free costs nothing`;
  - one ticket type of each kind per event.
- `schedule_sessions`.
- Every relationship is **`lazy="raise"`**.

**Endpoints**

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/health` | async, checks PostgreSQL |
| GET | `/api/v1/events` | upcoming published events, soonest first. Filters: `category`, `city`, `featured`, `from`/`to` (time zone required), `includePast`, `limit`, `offset` |
| GET | `/api/v1/events/{id}` | detail: full organizer, ticket types (cheapest first, `seatsLeft`). Never `meetingUrl` (ticket holders only) |
| GET | `/api/v1/events/{id}/sessions` | the agenda |
| GET | `/api/v1/organizers/{id}` | profile + `upcomingEventCount` |
| GET | `/api/v1/organizers/{id}/events` | their events, same filters |
| GET | `/lab/...` | 7 lab endpoints, only when `LAB_ENABLED=true` |

- Calculated, not stored: `priceType` (FREE/PAID), `attendeeCount` (sum of `sold`), `seatsLeft`.
- Drafts, cancelled and past events answer as if they didn't exist.

**Seed data:** `scripts/seed_demo_data.py`
- The Android app's fake data: 4 organizers and 8 events, dated relative to now, each with ticket types and a 3-part agenda.
- Plus 1 draft and 1 past event that the public must never see.

**The lab:** `app/api/routes/lab.py` + `scripts/lab_load_test.py`

**Tests:** 27, all async (`httpx.AsyncClient` + `ASGITransport`, pytest-asyncio, one event loop per run).

## The Lab: Measured

100 requests fired at once, each waiting 1 second. Uvicorn, one process, on this Mac (11 cores). "health" = how long a `GET /health` took when sent in the middle of the burst.

| Endpoint | Code | Predicted | **Measured** | /health during the burst |
| --- | --- | --- | --- | --- |
| `sync-sleep` | `def` + `time.sleep` | ~3 s | **3.09 s** | 0.00 s |
| `async-sleep` | `async def` + `await asyncio.sleep` | ~1 s | **1.17 s** | 0.00 s |
| `async-blocking` | `async def` + `time.sleep` | ~100 s | **100.68 s** | **100.58 s** (frozen) |
| `async-to-thread` | `await asyncio.to_thread(time.sleep, 1)` | ~7 s | **7.07 s** | 0.00 s |
| `db-sleep` | `SELECT pg_sleep(1)`, pool of 20 | ~5 s | **5.15 s** | **5.02 s** (no free connection) |

What the numbers say:
- **`sync-sleep` = 3 rounds:** 40 threads → requests 1–40, 41–80, 81–100.
- **`async-sleep`:** all 100 wait together on **one** thread (`MainThread`).
- **`async-blocking`:** one blocking call in `async def` made the server serve requests one at a time. `/health`, which does nothing slow, waited 100 s.
- **`async-to-thread`:** fixed, but now limited by asyncio's default thread pool. That pool is 15 threads here, so 7 rounds.
- **`db-sleep`, the one I hadn't predicted:**
  - The loop was free; the **connection pool** was not.
  - `/health` also needs a connection, so it queued behind the 100 slow queries (5 s).
  - In an async app, a slow query that holds a connection slows down **unrelated** endpoints. Phase 6 builds on this ("never hold a connection while waiting on something else").

Run it yourself:
1. `uvicorn app.main:app --port 8002`
2. `python -m scripts.lab_load_test`

## Backend Concepts Demonstrated

- The event loop: one thread, cooperative multitasking at each `await`
- `def` (thread pool) vs `async def` (event loop) endpoints, and the "blocking inside async" bug
- `asyncio.to_thread` for blocking work; `TaskGroup` for running several calls at once (`/lab/concurrent`)
- `AsyncSession`:
  - `expire_on_commit=False`;
  - one query at a time per session;
  - no lazy loading (`lazy="raise"`, `joinedload` vs `selectinload`).
- The connection pool as the limit in async apps; 503 + Retry-After for overload
- Async Alembic: `run_sync` bridges sync migration code onto an async connection
- Async tests: `AsyncClient` + `ASGITransport`, one session-wide event loop
- A stored counter (`sold`) protected by CHECK constraints, prepared for Phase 5
- Partial indexes; hiding drafts as 404; private fields (`meetingUrl`) left out of public responses

## Data Flow

```text
GET /api/v1/events?category=DESIGN
  middleware: request id -> ContextVar (this task's own copy)
  get_db():       async with SessionLocal()        borrow a pooled asyncpg connection
  EventService.list_events
    EventRepository.list_published
      await db.scalar(SELECT count(*) ...)        suspend; the loop serves other requests
      await db.scalars(SELECT events JOIN organizers ... LIMIT 20)
          + selectinload: SELECT ticket_types WHERE event_id IN (...)   (same await)
    to_event_summary(): plain Python on loaded data (priceType, attendeeCount, seatsLeft)
  JSON (camelCase, money as strings, UTC times)
  get_db() exits: await session.close() -> connection back to the pool
```

## Important Files

- `app/core/database.py`: the async engine, session factory and the async rules
- `app/models/event.py`: the `lazy="raise"` note; `ticket_type.py`: why `sold` is stored
- `app/repositories/event_repository.py`: `await` placement, `joinedload` vs `selectinload`
- `app/services/event_service.py`: async vs plain functions in a service
- `app/api/routes/lab.py` + `scripts/lab_load_test.py`: the lab
- `alembic/env.py`: the async template explained
- `tests/conftest.py`: async test setup; `tests/test_lab.py`: the lab's claims as tests

## Problems Found and Fixed During This Phase

1. **Autogenerate doesn't drop ENUM types on downgrade** (as in SpendWise Phase 6). Hand-added `DROP TYPE`s. Tested with upgrade → downgrade → upgrade.
2. **The measuring tool was the bottleneck.**
   - The first lab runs showed `async-sleep` at 2.1 s instead of ~1 s.
   - A probe showed ~70 of 100 requests taking 2 s, but only when the load-test client was reused between bursts. With a fresh client: 100 of 100 in 1 s.
   - The client's kept-alive connections were queuing requests (I didn't dig into httpx's internals). The script now uses a fresh client per burst.
   - Lesson: verify the load generator before trusting its numbers.
3. **PostgreSQL wasn't running** (Postgres.app was closed). Started it with `open -a Postgres`.
4. A leftover line in a new test (an unused extra engine) was removed before the first run.

## Interview Notes

- *"Is async faster?"*
  - Not per request: `async-sleep` and `sync-sleep` each take 1 s for one user.
  - Async holds **many more waiting requests per process** (100 at once in 1.17 s on one thread, vs 3 rounds with 40 threads).
- *"What happens if you call a blocking function in an async endpoint?"*
  - The event loop stops, and every request on the process waits. Measured: 100 requests took 100 s, and even `/health` took 100 s.
  - Fix: an async library, or `await asyncio.to_thread(...)`.
- *"Why does SQLAlchemy raise MissingGreenlet?"*
  - Something triggered implicit I/O (a lazy relationship, or an expired attribute after commit) where no `await` is possible.
  - Fix: eager loading, `expire_on_commit=False`, `lazy="raise"`.
- *"Can I run two queries in parallel on one AsyncSession?"*
  - No: one session = one connection = one query at a time. Parallel queries need separate sessions.
- *"Where's the bottleneck in an async API under load?"* Usually the database connection pool (and PostgreSQL's `max_connections`), no longer threads. Return 503 + Retry-After when the pool times out.
- *"`joinedload` or `selectinload`?"*
  - `joinedload` for many-to-one (one JOIN, no duplicated parent rows).
  - `selectinload` for collections (one extra `IN` query, parent rows not repeated).

## Learning Checklist

- [ ] Run `python -m scripts.lab_load_test` and explain each row, especially the two "health" numbers that aren't 0
- [ ] Change `/lab/async-sleep` to use `time.sleep`, run `pytest tests/test_lab.py`, and explain which test fails and why (then change it back)
- [ ] Remove `joinedload(Event.organizer)` from `list_published` and read the error from `GET /api/v1/events`
- [ ] Set `SQL_ECHO=true`, call `GET /api/v1/events`, and find the `selectinload` query with `IN (...)`
- [ ] Explain why `seats_left` on `TicketType` is safe in async code but a relationship read isn't
- [ ] Explain why `get_event_service` is `async def` even though it awaits nothing
- [ ] Explain why `/health` waited 5 s during the `db-sleep` burst

## Future Improvements (planned)

- **Phase 2:** users, roles and auth (JWT + rotating refresh tokens, now async; Argon2 moved off the loop with `to_thread`); organizers linked to user accounts
- `/events/featured` from the roadmap became a filter (`?featured=true`), so it combines with the others
- **Phase 4:** cursor paging replaces offset; full-text search
