# Evently API Roadmap

Backend for the Evently Android app (`~/AndroidStudioProjects/Evently`), built phase by phase like SpendWise.
Each phase ends with:
- passing tests;
- a `docs/PHASE_N_SUMMARY.md`;
- an updated README and LEARNING_NOTES;
- a review, then a commit.

**Status:** Phases 1–7 done (Phase 7 awaiting review). See `docs/PHASE_N_SUMMARY.md`.

## Why Evently, and Why Async

Evently is the next project in the order chosen during SpendWise:
**Evently → Momentum → DevJourney → ConnectHub.**

SpendWise taught the core backend skills with **sync** FastAPI:
- authentication and data that belongs to one user;
- money handling;
- SQL aggregation;
- background jobs;
- production basics.

Evently keeps all of that and adds what SpendWise couldn't teach well:

1. **Async Python.** `async def`, the event loop, `AsyncSession`, and making many outside calls at the same time. This is the main reason for the project. AI engineering is mostly waiting on slow outside services (LLM APIs, vector databases), and async is how Python waits well. `docs/LEARNING_NOTES.md` explains sync vs async in detail.
2. **Concurrency on shared data.** In SpendWise every row belonged to one user, so users never competed for the same row. In Evently, 500 people may want the last 10 seats of one event at the same second.
3. **Roles.** Attendees, organizers and admins can do different things to the **same** events.
4. **Content that everyone shares plus per-user state on it.** An event is public, but "saved", "RSVPed" and "bookmarked" are different for each user.

## What the Android App Needs (from the app's code)

The app currently runs on fake APIs (`core/network/EventApiService.kt`, `OrganizerApiService.kt`, `ScheduleApiService.kt`) with Room and DataStore.

| App feature | Comes from the API | Stays on the phone |
| --- | --- | --- |
| Discover: featured and upcoming events, categories | ✅ | Room cache for offline reading |
| Search: text, category, dates, free/paid, online/offline, RSVP status | ✅ (server-side search) | Recent searches (private, device-only, like dark mode in SpendWise) |
| Event detail: organizer, agenda, attendee count | ✅ | |
| Save / unsave an event | ✅ (so it syncs across devices) | |
| RSVP with a ticket type and a note → a ticket with a QR code | ✅ (the server decides whether a seat is free) | |
| Tickets: upcoming / past, cancel | ✅ | |
| Schedule: sessions, bookmark a session | ✅ | |
| Organizer profile and their events | ✅ | |
| Profile: name, email, avatar | ✅ | |
| Settings: notifications, reminder time, preferred city | ✅ (the server sends the reminders) | |
| Settings: theme, dynamic colour, first launch | | ✅ (a property of this phone) |
| Reminders and the daily summary | Server decides **when** (Phase 6) | The phone shows them |

The app is attendee-only. Organizers need endpoints to create events, so the API gets an **organizer side** too. It can be used from Swagger or curl, or by an organizer screen added to the app later.

## Technical Decisions

Carried over from SpendWise unchanged:
- UUID ids;
- `TIMESTAMPTZ` in UTC;
- native PostgreSQL enums;
- camelCase JSON;
- Alembic;
- Argon2id password hashes;
- JWT access tokens + rotating refresh tokens;
- the error shape `{detail, code, requestId, errors?}`;
- request IDs in logs;
- money as `NUMERIC` sent as JSON strings;
- one service object per request.

New or different:

| Decision | Choice | Why |
| --- | --- | --- |
| Concurrency model | **Async**: `async def` endpoints, SQLAlchemy 2 `AsyncSession` | Learn the event loop. Fits this app's long waits (live seat counts, sending notifications to many phones at once) |
| PostgreSQL driver | **asyncpg** (`postgresql+asyncpg://`) | The most widely used async PostgreSQL driver with SQLAlchemy. psycopg 3 also has an async mode; asyncpg shows a second driver and its differences |
| Outside HTTP calls | `httpx.AsyncClient`, one shared client created in the lifespan | Async version of `requests`; reuses connections |
| Tests | pytest + `httpx.AsyncClient(transport=ASGITransport(app))` + **pytest-asyncio** (`asyncio_mode = auto`, one event loop per run) | `TestClient` hides async; these tests run the real async code and can fire requests concurrently |
| Migrations | `alembic init -t async` | The async template runs migrations through `connection.run_sync` |
| Python | 3.15 (installed) | `asyncio.TaskGroup` and `asyncio.timeout` need 3.11+ |
| Port | **8002** | 8000 = Movie Explorer, 8001 = SpendWise |
| Seat counting | Each ticket type stores `sold` next to `capacity`, with `CHECK (sold <= capacity)` | A deliberate exception to SpendWise's "derived, never stored" rule. A counter with a CHECK and a conditional UPDATE is what stops overselling (Phase 5) |
| Pagination | **Cursor (keyset)** for event lists | Feeds that change while you scroll; no duplicates or skipped events, unlike offset |
| Search | PostgreSQL full-text search (`tsvector` + GIN index) | Real word matching and ranking ("design workshops" finds "Workshop: Design Systems") without a separate search server |
| Payments | None: "paid" tickets have a price but booking is a reservation | Payments are a project of their own |

## Data Model (first sketch)

```text
users            id, email, password_hash, full_name, avatar_url, role (attendee|organizer|admin),
                 time_zone, preferred_city, reminder_minutes_before, notifications_enabled
refresh_tokens   as in SpendWise
organizers       id, user_id (unique, the organizer's login), name, bio, avatar_url
events           id, organizer_id, title, description, category (8 values), status (draft|published|cancelled),
                 starts_at, ends_at, location_type (online|offline|hybrid), venue_name, address, city,
                 meeting_url, banner_url, is_featured, search_vector (generated), created_at, published_at
ticket_types     id, event_id, kind (free|standard|vip|workshop_pass), price NUMERIC(10,2), currency,
                 capacity, sold                       CHECK (0 <= sold AND sold <= capacity)
tickets          id, event_id, ticket_type_id, user_id, status (registered|cancelled|checked_in),
                 attendee_note, code (for the QR), created_at, cancelled_at, checked_in_at
                 UNIQUE (user_id, event_id) WHERE status <> 'cancelled'   -- one active ticket per event
schedule_sessions id, event_id, title, speaker_name, starts_at, ends_at
saved_events     (user_id, event_id) primary key, saved_at
session_bookmarks (user_id, session_id) primary key
idempotency_keys user_id, key, request_hash, response_status, response_body, created_at    (Phase 5)
outbox           id, user_id, kind, payload JSONB, due_at, sent_at, attempts, last_error  (Phase 6)
```

`attendeeCount` = the sum of `sold` over the event's ticket types. `isSaved` / `isRsvped` are calculated per user with LEFT JOINs.

## API (first sketch)

```text
Public / attendee
  GET    /events?q=&category=&from=&to=&price=&location=&city=&featured=&cursor=&limit=
  GET    /events?featured=true             (a filter, not a separate endpoint, so it combines with the others)
  GET    /events/{id}                      organizer, ticket types + seats left, isSaved, isRsvped
  GET    /events/{id}/sessions
  GET    /events/{id}/live                 Server-Sent Events: seats left, live   (Phase 7)
  GET    /organizers/{id}, /organizers/{id}/events
  PUT    /me/saved-events/{eventId}        DELETE same; GET /me/saved-events
  PUT    /me/bookmarks/{sessionId}         DELETE same
  POST   /events/{id}/rsvp                 Idempotency-Key header → 201 ticket · 409 sold out / already registered
  GET    /me/tickets?when=upcoming|past
  POST   /me/tickets/{id}/cancel
Organizer (role = organizer, own events only)
  POST   /organizer/events                 draft
  PATCH  /organizer/events/{id}
  POST   /organizer/events/{id}/publish    /cancel   (notifies every ticket holder, Phase 6)
  POST   /organizer/events/{id}/ticket-types, /sessions
  GET    /organizer/events/{id}/attendees
  POST   /organizer/check-in               {code} → idempotent
Auth (as SpendWise)
  POST /auth/register, /auth/login, /auth/refresh, /auth/logout · GET/PATCH /auth/me · GET/PATCH /settings
```

## Phases

| # | Phase | Main new concepts | Status |
| --- | --- | --- | --- |
| 1 | **Async foundation** + organizers and events (read) | Event loop; `create_async_engine` + asyncpg; `AsyncSession`, `expire_on_commit=False`; async Alembic; async tests; **the sync-vs-async lab** (measured); pool sizing when threads are no longer the limit; error format and request IDs carried over from SpendWise | ✅ Done |
| 2 | Users, roles and auth | Porting JWT + refresh tokens to async; **CPU work off the event loop** (Argon2 in `asyncio.to_thread` + a `Semaphore`, measured); roles and a `require_role` dependency; organizer accounts | ✅ Done |
| 3 | Organizer event management | Draft → published → cancelled state machine; ticket types and sessions; ownership by role; **no lazy loading in async** (`MissingGreenlet`, `selectinload`, `lazy="raise"`); N+1 queries (counted in a test); check-then-act races and `FOR UPDATE` | ✅ Done |
| 4 | Discovery | Full-text search (`tsvector`, GIN); filters; **cursor pagination**; featured/upcoming; saved events and bookmarks; per-user flags on shared content; denormalized search document; measured with EXPLAIN ANALYZE | ✅ Done |
| 5 | RSVP and tickets | **Overselling under concurrency**: conditional `UPDATE … WHERE sold < capacity` vs `SELECT … FOR UPDATE`, proved by a test firing 100 bookings at 10 seats with `asyncio.gather`; transactions in async; **idempotency keys** for mobile retries; partial unique index; cancel releases the seat; ticket codes and an idempotent check-in; load-tested over HTTP | ✅ Done |
| 6 | Notifications and background work | **Outbox pattern** (written in the same transaction as the RSVP); an async worker (SKIP LOCKED again); **fan-out**: sending to many phones at once with `TaskGroup` + `Semaphore` + timeouts + retries with backoff, against a fake push service; reminders N minutes before; "event cancelled" to all ticket holders; graceful shutdown and task cancellation; fan-out measured (10.4 s → 0.16 s) | ✅ Done |
| 7 | Real-time and production | **Server-Sent Events** (live seats left) vs polling vs WebSockets; detecting disconnects; rate limiting on login/RSVP; settings; a load test of booking; Docker with several Uvicorn workers; hot-row limit measured (1 event 187/s regardless of workers) | ✅ Done |
| 8A | Android integration, part 1 (app branch `feature/api-binding`) | Retrofit + encrypted tokens + **one refresh for many parallel 401s** (measured 4 → 1); Room as a cache (summary vs detail, per-user flags, wiped at logout); server-side search; booking with **client-side idempotency keys**; `Retry-After`; contract tests on recorded JSON | ✅ Done |
| 8B | Android integration, part 2 | Live seats in the app (OkHttp SSE in a `callbackFlow`, open only while visible, reconnect with backoff, measured); settings synced with `/settings` (one-field PATCH); notifications list; "Load more" with the cursor; the phone's time zone synced | ✅ Done (review) |

## Decisions Made at the Plan Review (2026-11-24)

- **Driver:** asyncpg.
- **Organizer side:** full organizer endpoints (Phase 3).
- **Order:** unchanged (search in Phase 4, before booking in Phase 5).

### Adjustments made during Phase 1

- `GET /events/featured` became the filter `GET /events?featured=true`.
- Offset paging for now (as in SpendWise); cursor paging arrives with search in Phase 4.

### Adjustments made during Phase 2

- User settings (preferred city, reminder time, notifications) stay in Phase 7; Phase 2 stores only the time zone.
- Password hashing got a concurrency limit (`PASSWORD_HASH_CONCURRENCY`, default 2) after the lab showed `to_thread` alone starving the loop of CPU.

### Adjustments made during Phase 3

- Ticket types and sessions are managed through the organizer's event (`/organizer/events/{id}/ticket-types`, `/sessions`) rather than as top-level resources.
- `isFeatured` stays an editorial (admin) decision; organizers can't set it. No admin endpoint for it yet.
- Phase 2's concurrent-refresh test was found not to prove its lock, and was fixed (see PHASE_3_SUMMARY.md).

### Adjustments made during Phase 4

- Cursor paging replaced offset/total on every event list (a breaking change before any client used it).
- `events.organizer_name` (a denormalized copy) was added so the search document can include the organizer.
- `isRsvped` and the RSVP-status filter move to Phase 5, which creates tickets.
- The planned parallel-queries lab was not built; Phase 4 instead proves the rule behind it (one AsyncSession refuses concurrent queries).

### Adjustments made during Phase 5

- `isRsvped` and the `rsvped` filter (deferred from Phase 4) are done.
- The RSVP path is `POST /events/{id}/rsvp`; cancelling is `POST /me/tickets/{id}/cancel` (a state change, kept as an action like Phase 3's).
- New 409 codes: `SOLD_OUT`, `ALREADY_REGISTERED`, `REGISTRATION_CLOSED`.
- The measured throughput limit (one CPU core per Uvicorn process) makes several workers a Phase 7 item.

### Adjustments made during Phase 6

- The `notifications` table is both the outbox and the user's inbox (`GET /me/notifications`).
- Per-user notification settings (on/off, reminder time) stay in Phase 7; Phase 6 uses `REMINDER_MINUTES_BEFORE` (60) for everyone.
- The daily summary from the app's spec is not built yet.
- Pushes go to a user id on a fake provider; real device tokens (FCM) come with the Android integration.

### Adjustments made during Phase 7

- Live seats use PostgreSQL LISTEN/NOTIFY with one hub per process (no Redis), and the stream is tested at the generator level plus a real-HTTP load test.
- Rate limits live in an UNLOGGED PostgreSQL table, shared by all workers.
- The settings endpoint (`notificationsEnabled`, `reminderMinutesBefore`, `preferredCity`) replaces Phase 6's global reminder time.
- Docker files are written but untested (no Docker on this machine).
- Taking the seat last was tried and reverted after measuring (see PHASE_7_SUMMARY.md).

### Adjustments made during Phase 8A

- Phase 8 is split: 8A = login, data and booking; 8B = live seats, settings, notifications, paging.
- No server change was needed: every screen of the app mapped onto existing endpoints.
- The app's local "saved" and "RSVP" tables were removed; the server's per-user flags are cached on the event row instead.
- The app's local event reminders (WorkManager) stay for now; whether the server's reminders replace them is decided in 8B, with the settings sync.

### Adjustments made during Phase 8B

- The local reminders stay: the server's reminders reach only the fake push provider until real push (FCM) exists. The reminder TIME is now one setting, shared by both.
- The time zone turned out to need syncing (found on the emulator), as in SpendWise 8B.
- "Load more" is on Discover only; search and saved lists show one page (up to 50 / 100).
- Still no server change: the Phase 7 stream, `/settings` and `/me/notifications` were used as built.
