# Evently API

Backend for the **Evently** Android app (`~/AndroidStudioProjects/Evently`): events, organizers, RSVPs and tickets, schedules, saved events and reminders.

This is the third backend in the learning path:
- **Movie Explorer:** first FastAPI app.
- **SpendWise:** sync FastAPI.
- **Evently:** the **async** one: `async def`, SQLAlchemy `AsyncSession` + asyncpg, concurrent outside calls, and seat booking under heavy concurrency.

## Status

| Phase | | |
| --- | --- | --- |
| 1 | Async foundation, events and organizers (read-only), the sync-vs-async lab | ✅ Done ([summary](docs/PHASE_1_SUMMARY.md)) |
| 2 | Users, roles (attendee / organizer / admin), async auth, password hashing off the loop | ✅ Done ([summary](docs/PHASE_2_SUMMARY.md)) |
| 3 | Organizer event management: drafts, publish checklist, cancel, ticket types, agenda | ✅ Done ([summary](docs/PHASE_3_SUMMARY.md)) |
| 4 | Discovery: full-text search, cursor paging, filters, saved events, bookmarks | ✅ Done ([summary](docs/PHASE_4_SUMMARY.md)) |
| 5 | RSVP and tickets: no overselling, idempotency keys, cancel, check-in | ✅ Done ([summary](docs/PHASE_5_SUMMARY.md)) |
| 6 | Notifications: transactional outbox, async worker, fan-out, retries, graceful shutdown | ✅ Done ([summary](docs/PHASE_6_SUMMARY.md)) |
| 7 | Real-time and production: live seats (SSE + LISTEN/NOTIFY), settings, rate limits, workers, Docker | ✅ Done ([summary](docs/PHASE_7_SUMMARY.md)) |
| 8A | Android app on the API: login + refresh, events, server search, saved, booking with idempotency keys, tickets, profile (app branch `feature/api-binding`) | ✅ Done ([summary](docs/PHASE_8A_SUMMARY.md)) |
| 8B | Android: live seats over SSE, settings synced, the Notifications screen, "Load more", time-zone sync | ✅ Done, in review ([summary](docs/PHASE_8B_SUMMARY.md)) |

Start reading with [docs/LEARNING_NOTES.md](docs/LEARNING_NOTES.md): sync vs async in detail, with the lab's measured numbers.

## Tech Stack

| Part | Tool | SpendWise used | Android comparison |
| --- | --- | --- | --- |
| Web framework | FastAPI, `async def` endpoints | FastAPI, `def` endpoints | Retrofit interface, but on the server side |
| Server | Uvicorn (one event loop per process) | Uvicorn (40-thread pool) | |
| ORM | SQLAlchemy 2 **`AsyncSession`** | SQLAlchemy 2 `Session` | Room with `suspend` DAOs |
| Driver | **asyncpg** | psycopg 3 | |
| Migrations | Alembic, **async template** | Alembic | Room `Migration` objects |
| Tests | pytest + **pytest-asyncio** + `httpx.AsyncClient` | pytest + `TestClient` | JUnit + `runTest { }` |

## Deployment (AWS EC2)

Runs on the same EC2 instance as SpendWise and Movie Explorer: one Nginx site with HTTPS, one path per API. This API lives at **`https://<domain>/evently/`**, as the `evently-api` systemd service on `127.0.0.1:8002`. One-time setup is `deploy/ec2/setup_server.sh`; after that every deploy is one command from your Mac:

```bash
ssh spendwise-ec2 'sudo bash /opt/evently/evently-api/deploy/ec2/deploy.sh'
```

Steps, the Neon URL change for asyncpg, and creating the first admin on the server: **[docs/DEPLOY_EC2.md](docs/DEPLOY_EC2.md)**.

## Project Structure

```text
evently-api/
├── app/
│   ├── main.py                 ← app, lifespan, routers (lab only when LAB_ENABLED)
│   ├── core/                   ← config, ASYNC database, errors (+503), logging, middleware
│   ├── models/                 ← users, organizers, events, ticket_types, sessions, tickets, saved/bookmarks, keys
│   ├── schemas/                ← JSON shapes (camelCase)
│   ├── repositories/           ← async queries (joinedload / selectinload)
│   ├── services/               ← async business logic, the notification worker
│   ├── fakes/                  ← a fake push provider (Phase 6)
│   └── api/routes/             ← auth, events, organizers, me (saved, bookmarks), organizer (me + my events), admin, health, lab
├── alembic/                    ← migrations (async env.py)
├── scripts/
│   ├── seed_demo_data.py       ← the Android app's demo events + demo logins
│   ├── create_admin.py         ← the ONLY way to create an admin
│   ├── explain_search.py       ← EXPLAIN ANALYZE on 50,000 fake events (rolled back)
│   ├── booking_load_test.py    ← N users book one event at once over HTTP (cleans up)
│   ├── run_worker.py           ← the notification worker as its own process
│   ├── notification_fanout_demo.py ← fan-out timings at different concurrency limits
│   ├── live_seats_load_test.py ← hundreds of live viewers + a booking burst
│   └── lab_load_test.py        ← the sync-vs-async measurements
├── tests/                      ← async tests (143)
├── deploy/ec2/                  ← AWS EC2: setup_server.sh, deploy.sh, run.sh, systemd unit, Nginx files, secrets template
├── Dockerfile, docker-compose.yml ← one image, 5 services (UNTESTED: no Docker here)
└── docs/                       ← ROADMAP, LEARNING_NOTES, PHASE_N_SUMMARY, DEPLOY_EC2
```

## Setup

Requirements: Python 3.11+ (3.15 used), PostgreSQL (Postgres.app). Start Postgres.app first (`open -a Postgres`).

1. Create the database user and databases in `psql -h localhost -d postgres`:

   ```sql
   CREATE ROLE evently_api_user WITH LOGIN PASSWORD 'choose-a-password';
   CREATE DATABASE evently_db OWNER evently_api_user;
   CREATE DATABASE evently_test_db OWNER evently_api_user;
   ```

2. Create `.env` from the example and put the password in both URLs:

   ```bash
   cp .env.example .env
   ```

3. Install and migrate:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements-dev.txt
   alembic upgrade head
   python -m scripts.seed_demo_data
   ```

4. Run:

   ```bash
   fastapi dev app/main.py --port 8002
   ```

   Open http://127.0.0.1:8002/docs. Try `GET /api/v1/events`.

5. Log in ("Authorize" in /docs) as `attendee@evently.app` or `mobile-craft@evently.app` (an organizer), with the `DEMO_USER_PASSWORD` from `.env`. For an admin:

   ```bash
   python -m scripts.create_admin --email you@example.com --name "Your Name"
   ```

## Common Commands

| Task | Command |
| --- | --- |
| Run the API | `fastapi dev app/main.py --port 8002` |
| Run the tests | `pytest` |
| Re-seed the demo data | `python -m scripts.seed_demo_data --reset` |
| Create an admin | `python -m scripts.create_admin --email you@example.com --name "You"` |
| Measure the search and paging indexes | `python -m scripts.explain_search` |
| Booking load test (server running) | `python -m scripts.booking_load_test --users 1000 --seats 100` |
| Fake push provider | `uvicorn app.fakes.push_provider:app --port 8003` |
| Notification worker (own process) | `python -m scripts.run_worker` |
| Fan-out measurements | `python -m scripts.notification_fanout_demo` |
| Watch live seats | `curl -N http://127.0.0.1:8002/api/v1/events/<id>/live` |
| Live seats load test (server running) | `python -m scripts.live_seats_load_test` |
| Several workers | `uvicorn app.main:app --port 8002 --workers 4 --timeout-graceful-shutdown 10` |
| Check for unused imports | `python -m pyflakes app tests scripts` |
| The sync-vs-async lab | `uvicorn app.main:app --port 8002`, then `python -m scripts.lab_load_test` |
| New migration | `alembic revision --autogenerate -m "describe change"` (then check it, especially enum types) |
| Apply migrations | `alembic upgrade head` |
| Models and DB in sync? | `alembic check` |

## Reading Order for Phase 1

1. `docs/LEARNING_NOTES.md`, sections 1–11: the theory and the measured numbers
2. `app/api/routes/lab.py`: the same wait written five ways
3. `app/core/database.py`: the async engine and session, and why the pool is now the limit
4. `app/models/event.py`: why every relationship is `lazy="raise"`
5. `app/repositories/event_repository.py`: where `await` goes, `joinedload` vs `selectinload`
6. `app/services/event_service.py`: which functions are async and which aren't
7. `alembic/env.py`: `run_sync`
8. `tests/conftest.py` and `tests/test_lab.py`: async tests and concurrency inside a test
