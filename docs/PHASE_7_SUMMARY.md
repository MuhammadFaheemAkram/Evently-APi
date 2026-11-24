# Phase 7: Real-Time and Production

## Phase Goal

Make the API ready for real traffic. Four parts:
- **Live "seats left"** on every watching phone, using Server-Sent Events fed by PostgreSQL `LISTEN/NOTIFY`.
- **Per-user settings** the server acts on.
- **Rate limiting** that works across processes.
- **Running several Uvicorn workers**, measured, plus a Docker setup.

The async lessons:
- **long-lived connections** that cost no thread and no database connection;
- a **single listener** fanning updates out to thousands of viewers.

## What Was Implemented

**Settings** (`GET` / `PATCH /api/v1/settings`)
- `notificationsEnabled`: off = the worker marks this user's pushes SKIPPED, with the reason.
- `reminderMinutesBefore` (5–1440):
  - used at booking time;
  - **changing it moves the reminders already queued** (one `UPDATE ... FROM events`).
- `preferredCity`: stored for the app; the API never filters by it on its own.
- Theme and dynamic colour stay on the phone, as in SpendWise.

**Rate limiting** (`app/core/rate_limit.py`)

| Endpoint | Limit |
| --- | --- |
| Login | 20 / minute per IP, 5 / minute per email |
| Booking | 10 / minute per user |

- Over the limit → **429 `RATE_LIMITED`** + `Retry-After`.
- A fixed-window counter in an **UNLOGGED** PostgreSQL table, shared by every worker process.
- One atomic `INSERT ... ON CONFLICT DO UPDATE SET count = count + 1 RETURNING count`.
- **The count is committed before the login is checked.** Otherwise a failed login's rollback would un-count it.

**Live seats** (`GET /api/v1/events/{id}/live`, `text/event-stream`)
- Bookings, ticket cancellations, ticket-type changes and event cancellations send `pg_notify('seats_changed', event_id)` **inside their transaction**: delivered only after COMMIT.
- **`LiveSeatsHub`**, one per process (`app/core/live_seats.py`):
  - a dedicated asyncpg connection runs `LISTEN`;
  - loads the event's seats **once per change** and hands the snapshot to every viewer's `asyncio.Queue` (size 1, newest wins);
  - notifications arriving during a load are merged into one more load.
- **The stream** (`app/services/live_stream.py`, an async generator):
  - `retry: 3000`, then `event: seats`, then `: keep-alive` every 15 s;
  - `event: closed` when the event is cancelled;
  - unsubscribes in `finally` when the phone disconnects.
- **No viewer holds a database connection.** The endpoint gets a session *factory* (`SessionFactory`), not a session.
- `/lab/live-stats` shows the hub's counters.

**Production**
- The booking load test can spread users over several events (`--events`).
- `scripts/live_seats_load_test.py`: hundreds or thousands of live viewers plus a booking burst.
- `Dockerfile`, `docker-compose.yml`, `.dockerignore`:
  - services: db, migrate, api with 4 workers, worker, fake push provider;
  - a connection budget in the comments;
  - **written but never built: Docker isn't installed here.**
- pyflakes in `requirements-dev.txt`; unused imports removed.

**Tests:** 143 (15 new). The whole suite passed 8 runs out of 8 after the flaky-test fixes below.

## The Measurements

**1. Rate limiting** (`tests/test_phase7.py`)

| Case | Result |
| --- | --- |
| 6 wrong passwords in a minute | `[401, 401, 401, 401, 401, 429]` |
| The same, with the early commit removed (an experiment) | `[401, 401, 401, 401, 401, 401]`: **never limited** |
| 20 simultaneous logins against a limit of 10 | exactly 10 × 401 and 10 × 429 |

**2. Live seats over real HTTP** (`python -m scripts.live_seats_load_test`, one Uvicorn process)

| Viewers / bookings | Last viewer saw the final number | Updates per viewer | NOTIFYs → snapshot queries | DB connections with all streams open |
| --- | --- | --- | --- | --- |
| 1 / 1 (manual check) | 57 ms after the booking request was sent | — | 1 → 1 | — |
| 500 / 50 | **111 ms** after the last booking returned | 16 | 50 → **18** | 2 → 11 |
| 1,000 / 200 | **505 ms** after the last booking returned | 18 | 200 → **18** | 11 → 11 |

- Every viewer ended on the right number.
- The server process used ~175 MB before, and ~207–224 MB with the streams open.
- Polling instead would cost each viewer one request per refresh interval: 1,000 viewers asking once a second = 1,000 requests/s of mostly "nothing changed".

**3. Several Uvicorn workers** (`booking_load_test`, 2,000 bookings, 8 client processes)

| Bookings spread over | 1 worker | 4 workers |
| --- | --- | --- |
| 1 event (every booking updates the same `ticket_types` row) | 187/s | **183/s** |
| 20 events | 235/s | **334/s** |

- **More processes don't help a hot row.** Every booking of one ticket type locks the same row until COMMIT, so they go one at a time whatever the number of processes.
- **Spread over 20 events,** the 4 workers help.
- **Single-event throughput fell from Phase 5's 278/s to ~187/s,** because each booking now does more work:
  - a committed rate-limit count;
  - two outbox rows;
  - a NOTIFY.

**4. An experiment that didn't work:** take the seat last, to hold the hot row's lock for less time.

| Order | 1 worker | 4 workers (repeated runs) |
| --- | --- | --- |
| Seat first (kept) | 187/s | 177, 189, 191, 184/s |
| Seat last | 220/s | 155, 157, 140, 190/s |

The results vary a lot between runs, so I sampled `pg_stat_activity` wait events during one run of each order:
- **Seat first:** almost all `Lock:transactionid`, an orderly queue for the row.
- **Seat last:** mostly `LWLock:BufferContent` and `MultiXact…`. My interpretation:
  - Each waiting transaction had already inserted its ticket.
  - That INSERT's **foreign-key check takes a shared lock on the same hot `ticket_types` row**.
  - Dozens of such shared locks on one row turn into an expensive MultiXact.

**Decision:** I kept seat-first: simpler, an orderly queue, and not slower with several workers. The code comment in `booking_service.py` records the evidence. The real fixes for one very hot event (sharded counters, a booking queue) are in Future Improvements.

**5. Shutdown with an open live stream**

| Uvicorn started with | After SIGTERM |
| --- | --- |
| no flag | **still running after 25 s** (a live stream never ends by itself) |
| `--timeout-graceful-shutdown 5` | exited after 6 s; the phone reconnects (`retry: 3000`) |

The Dockerfile uses `--timeout-graceful-shutdown 10`.

## Backend Concepts Demonstrated

- **Real-time options:** polling vs Server-Sent Events vs WebSockets
- **SSE:** the text format, keep-alive comments, `retry:`, disconnects, and why the stream never holds a DB connection
- **PostgreSQL LISTEN/NOTIFY:** transactional (delivered on commit), one listener per process, broadcast to all processes
- **Fan-out of data, not queries:** one load per change, size-1 queues, coalescing
- **Rate limiting:**
  - fixed windows (and their minute-boundary weakness, which a test hit);
  - an atomic upsert counter;
  - shared state across processes;
  - commit-before-check;
  - an UNLOGGED table;
  - `Retry-After`;
  - IPs behind proxies.
- **A setting that changes data already queued** (re-timing reminders)
- **Scaling:** process count vs a hot row; reading `pg_stat_activity` wait events; foreign-key share locks and MultiXacts
- **Graceful shutdown with long-lived connections**
- **Containers:** one image, several services, a connection budget

## Data Flow

```text
Phone A: GET /api/v1/events/{id}/live            Phone B: POST /api/v1/events/{id}/rsvp
  subscribe(queue) -> first snapshot                RateLimiter.hit (commit)
  `event: seats  data: {"seatsLeft": 44}`           ... claim seat, INSERT ticket, outbox ...
  suspended at queue.get()  (no thread,             SELECT pg_notify('seats_changed', id)
  no DB connection)                                 COMMIT  ──► PostgreSQL delivers the NOTIFY
                                                                  to every LISTENing process
                         LiveSeatsHub._on_notification (on the event loop)
                           -> one task: load_snapshot (short session)  [more NOTIFYs meanwhile = "dirty"]
                           -> publish: every viewer's queue gets {"seatsLeft": 43}
  queue.get() returns -> `event: seats  data: {"seatsLeft": 43}`     (57 ms after B's request)
```

## Important Files

- `app/core/live_seats.py` (the hub, polling vs SSE vs WebSockets), `app/services/live_stream.py` (the SSE generator)
- `app/core/rate_limit.py` (the trap, fixed windows, proxies), `app/models/rate_limit.py` (UNLOGGED)
- `app/services/settings_service.py` (re-timing queued reminders), `app/api/routes/settings.py`
- `app/services/booking_service.py` (the seat-order experiment in a comment)
- `scripts/live_seats_load_test.py`, `scripts/booking_load_test.py --events`
- `Dockerfile`, `docker-compose.yml` (untested)
- `tests/test_phase7.py`

## Problems Found and Fixed During This Phase

1. **Two flaky tests**, found by running the suite 8 times after one unexplained failure:
   - **The login limit test failed about 1 run in 8.** Six attempts sometimes straddled the turn of a minute, the fixed window restarted, and the sixth got through: the documented fixed-window weakness, met for real. The limiter's clock is now a function (`utc_now`), frozen at mid-minute in tests.
   - **The coalescing test assumed 20 bookings always coalesce.** Run alone it failed 12 out of 12 (20 loads), because each load finished before the next booking committed. It now slows the load on purpose and asserts fewer loads than notifications.
2. **A name clash in `conftest.py`:** `import app.core.rate_limit` rebound the name `app`, which is the FastAPI app there, and every test errored at setup. Fixed with an alias.
3. **SQLAlchemy column defaults apply at INSERT.** A test built an unsaved `User`, whose `notifications_enabled` was `None`, not `True`.
4. **The load-test script got a `ReadError` on a reused idle connection.** Most likely Uvicorn's 5 s keep-alive timeout closed it just as it was reused; that is probably also Phase 5's one-off error. Control requests now use a fresh client.
5. **Autogenerate missed the new CHECK on `users`** (the Phase 3 lesson again). It did keep the `UNLOGGED` prefix.
6. **The seat-last experiment.** Reverted after measuring; see above.

## Interview Notes

- *"Polling, SSE or WebSockets?"*
  - Polling: simple, but wasteful at scale.
  - SSE: one-way, plain HTTP, auto-reconnect; ideal for live counters and feeds.
  - WebSockets: two-way (chat, games).
- *"How do you push database changes to clients across several servers?"*
  - A pub/sub channel every server listens to: PostgreSQL `LISTEN/NOTIFY` here, Redis pub/sub or Kafka at larger scale.
  - Each server fans out to its own connected clients.
- *"How many DB connections do 1,000 open streams need?"* None while idle. Load each change once per process and push it to in-memory queues. Measured: 1,000 streams, 11 connections.
- *"How do you rate-limit across several instances?"* Shared state with an atomic counter (Redis `INCR` + `EXPIRE`, or a PostgreSQL upsert). And count before doing the work, in its own transaction.
- *"We added servers and throughput didn't change. Why?"*
  - Look for a serialization point: a hot row or a global lock.
  - Measured: one event gave 187 → 183/s with 4× the workers; 20 events gave 235 → 334/s.
  - Use `pg_stat_activity` wait events to see what's waited on.
- *"Why might shortening a transaction make things slower?"* Here: foreign-key checks share-locked the same hot row, creating MultiXact contention. Always measure, more than once.

## Learning Checklist

- [ ] `curl -N http://127.0.0.1:8002/api/v1/events/<id>/live` in one terminal; book that event in Swagger and watch the stream
- [ ] Run `python -m scripts.live_seats_load_test` and explain "NOTIFYs → snapshot queries"
- [ ] Try 6 wrong passwords in Swagger and read the 429's `Retry-After`
- [ ] Remove the `commit()` in `RateLimiter.hit`, run `pytest -k failed_logins`, and put it back
- [ ] Run `booking_load_test --events 1` and `--events 20` against `uvicorn --workers 4` and explain the difference
- [ ] Start Uvicorn without `--timeout-graceful-shutdown`, open a live stream, press Ctrl+C, and explain what you see
- [ ] Explain why the live endpoint takes a session factory instead of `DbSession`

## Future Improvements

- **Phase 8:** the Android app (on `feature/api-binding`):
  - Retrofit, auth and Room as a cache;
  - live seats with okhttp-sse;
  - FCM device tokens.
- **For one very hot event:**
  - **split the seat counter over N rows** and take a seat from a random one, so N bookings can proceed at once;
  - or queue bookings and confirm them asynchronously.
- **The live hub:** reconnect the LISTEN connection, and re-send snapshots afterwards.
- **Docker:** build and run the files on a machine with Docker; add CI.
- **Rate limiting:** sliding windows or token buckets; Redis once there are many servers.
