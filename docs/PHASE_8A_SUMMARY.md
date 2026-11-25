# Phase 8A Summary: The Android App on the Async API

## Phase Goal

Connect the Evently Android app (`~/AndroidStudioProjects/Evently`, branch `feature/api-binding`) to this API, replacing its three fake services.

This is the CLIENT side of everything Phases 1 to 7 built:
- the login and refresh tokens of Phase 2;
- the cursor pages and per-user flags of Phase 4;
- the bookings, 409 codes and idempotency keys of Phase 5;
- the `Retry-After` of Phase 7.

Each one needs matching code on the phone, and some only make sense once a real client uses them.

**No server code changed in 8A.** The API was already shaped after the app (Phase 1's "What the Android App Needs" table), and that turned out to be enough. The work, and the lessons, are on the phone.

Phase 8 is split like SpendWise's:
- **8A (this):** login, data, booking.
- **8B:** live seats over SSE, settings sync, notifications, "load more".

## What Was Implemented (Android)

| Area | What |
| --- | --- |
| Network | Retrofit 3 + OkHttp 4 + kotlinx.serialization. `EventlyApi`: 17 endpoints. The base URL comes from `BuildConfig` (`-PeventlyApiBaseUrl`); cleartext HTTP is allowed only for the emulator and localhost |
| Auth | Ported from SpendWise 8A: <ul><li>a Keystore-encrypted token store, excluded from backups</li><li>`AuthInterceptor`</li><li>a `synchronized` `TokenAuthenticator`</li><li>a login/sign-up screen and a session gate</li><li>Log out in Settings</li></ul> |
| Errors | `ApiException` with the server's `detail`, `code`, `requestId` and field errors. New: `retryAfterSeconds` from the `Retry-After` header (Phase 7's 429) |
| Room | Version 2 is a CACHE: <ul><li>no foreign keys, destructive migration</li><li>wiped at login and logout</li><li>`saved_events` and `rsvps` tables removed: the flags now live on the event row, as the server sends them</li><li>new `ticket_options` table</li><li>tickets carry a copy of their event</li></ul> |
| `EventCache` | One class writes server events into Room, for every repository: <ul><li>summaries never erase details</li><li>a card's small organizer never overwrites a full one</li><li>a detail replaces its ticket types</li></ul> |
| Discover | `GET /events?featured=true` and `GET /events` **in parallel** (`async`/`await`); events the server no longer lists leave the cache (unless saved or booked) |
| Search | Server-side full-text search with filters, observed from Room by id (in the server's order). An offline fallback uses the old LIKE search |
| Event detail | Ticket types with seats left; "50 seats left" on the screen; a 404 deletes the cached copy |
| RSVP | The event's real ticket types (a sold-out chip is disabled). Bookings send an **Idempotency-Key**: the same key while retrying the same form, a new one when the form changes. 409 messages are shown as the server wrote them; `SOLD_OUT` reloads the event |
| Tickets | `GET /me/tickets?when=upcoming` and `past` in parallel; cancel by ticket id; "Event cancelled" / "Checked in" labels |
| Schedule | The day number is calculated on the phone, in the phone's time zone; bookmarks go to the server |
| Profile | `GET /auth/me` and `PATCH /auth/me` (the email is read-only: the server rejects it) |
| Sync worker | `FakeEventSyncWorker` became `EventSyncWorker`: does nothing while logged out, retries offline, gives up on a 4xx/5xx |
| Removed | The fake services, the fake data, `DemoDataInitializer`, "Reset demo" / "Clear cache" |
| Tests | <ul><li>JVM tests: 26 → **53**. New: authenticator vs MockWebServer, error parsing, idempotency rules, contract tests on JSON recorded from this API</li><li>instrumented tests: 18 → **24**. New: the cache rules on real SQLite, the sold-out chip, Log out</li></ul> |

## The Measurements

Emulator: Pixel 10 Pro AVD. API: one Uvicorn process on the Mac. Times are from the app's HTTP log and the server log.

**1. Parallel requests (Discover).** Both requests left the phone in the same millisecond (`02:18:41.997`), and both answers arrived about 520 ms later.

| Request | Sent | Took |
| --- | --- | --- |
| `GET /events?limit=50` | 41.997 | 512 ms |
| `GET /events?featured=true&limit=50` | 41.997 | 527 ms |

So the refresh took 527 ms instead of about 1,040 ms sequentially. It's the phone-side `asyncio.gather`.

Profile does the same with three requests: profile, tickets, saved. All three left within 70 ms and were all answered by +216 ms.

**2. The refresh race, for real.**
- **Setup:** the API was restarted with a different `JWT_SECRET_KEY`. Every access token the app held became invalid. The refresh token still worked: it's a random string stored hashed in PostgreSQL, not a JWT.
- **What happened:** the app was opened, and four requests started together (Discover's two plus the startup sync's two).

Server log:

```text
GET  /api/v1/events        401   19.3 ms
GET  /api/v1/events        401    0.8 ms
POST /api/v1/auth/refresh  200   44.6 ms     <- exactly ONE refresh
GET  /api/v1/events        401    1.1 ms
GET  /api/v1/events        401    0.9 ms
GET  /api/v1/events        200   44.2 ms     <- all four retried with the new token
GET  /api/v1/events        200   61.9 ms
GET  /api/v1/events        200   62.2 ms
GET  /api/v1/events        200   62.1 ms
```

Four 401s led to one refresh. Without the `synchronized` block, the second refresh would have sent an already-rotated refresh token. The server treats that as theft (Phase 2) and revokes the whole login, so the user would be logged out.

**3. A booking, end to end:**

```text
POST /events/{id}/rsvp   Idempotency-Key: 153e9b80-...   201   521 ms
GET  /events/{id}        (new seat count)                200   106 ms
GET  /me/tickets x2      (Tickets screen opens)          200   13 / 512 ms
POST /me/tickets/{id}/cancel                             200   514 ms
```

**4. Logout.** `POST /auth/logout` returned 204, and then all seven Room tables held 0 rows (the database was copied off the emulator and counted with `sqlite3`).

**5. Cold start: about 10 s, but not because of this code.**

| | Cold start |
| --- | --- |
| Evently | 9.1 / 11.9 / 12.6 s |
| SpendWise, same emulator | 10.4 s |

The Mac had 121 MB of free memory and was swapping heavily, so the emulator itself was slow. Its own system processes also logged "Skipped 80 frames".

The first launch after install even hit an ANR: WorkManager's job wasn't answered in time while the app's code was still being compiled.

## Backend Concepts Demonstrated (From the Client's Side)

| Server feature (phase) | What the client has to do |
| --- | --- |
| Refresh-token rotation and reuse detection (2) | Refresh **once** for many parallel 401s; otherwise the reuse detection logs the user out |
| Per-user flags on shared content (4) | Store `isSaved`/`isRsvped` with the cached event, and wipe the cache when the user changes |
| Summary vs detail responses (1, 4) | Never let a summary overwrite fields only the detail has |
| Cursor paging (4) | 8A shows the first page (50); "load more" with `nextCursor` is 8B |
| Full-text search (4) | Search on the server; the phone can't search events it never downloaded |
| Atomic seat claim + 409 codes (5) | Expect "no". Show the server's message, then reload the real numbers |
| Idempotency keys (5) | Keep the key across retries of the same request; change it when the request changes |
| Rate limits + `Retry-After` (7) | Read the header and tell the user how long to wait |
| Error shape + `requestId` (1) | One parser for every error; the request id links a phone bug report to a server log line |

## Data Flow

```text
Tap "Book ticket"
  RsvpViewModel: key = pendingKey ?: UUID (kept for retries of this same form)
  DefaultRsvpRepository
    POST /events/{id}/rsvp  {ticketTypeId, attendeeNote}  Idempotency-Key: key
       └─ OkHttp: AuthInterceptor adds the token; on 401 TokenAuthenticator refreshes once, retries
    201 -> ticket row upserted, event.isRsvped = 1, GET /events/{id} (new seats) -> EventCache
    409 -> ApiException("This ticket type is sold out.") -> snackbar; SOLD_OUT reloads the event
  Room Flows emit -> Tickets / Event detail / Discover update by themselves
```

## Important Files (Android, branch `feature/api-binding`)

| File | What |
| --- | --- |
| `core/network/EventlyApi.kt` | Every endpoint, with notes on the server's rules |
| `core/network/dto/EventDtos.kt`, `TicketDtos.kt` | JSON shapes; why enums and times are Strings |
| `core/network/ApiErrors.kt` | `ApiException` with `retryAfterSeconds` |
| `core/auth/*` | Tokens, interceptor, authenticator (ported from SpendWise) |
| `data/event/EventCache.kt` | The cache-writing rules |
| `core/database/dao/EventDao.kt` | `upsertSummaries`, `deleteOthers`, `clearSavedExcept` |
| `feature/rsvp/RsvpViewModel.kt` | The idempotency-key rules |
| `data/search/DefaultSearchRepository.kt` | Server search, offline fallback |
| `data/mapper/ScheduleMappers.kt` | Day numbers in the phone's time zone |
| `app/src/test/.../ApiContractTest.kt` + `resources/api/*.json` | Contract tests on recorded API JSON |
| `docs/BACKEND_INTEGRATION.md` | The Android-side overview |

## Problems Found and Fixed During This Phase

1. **The Idempotency-Key has a minimum length.** While recording JSON with curl, a key of `rec-1` got 422 ("at least 8 characters"). That's Phase 5's rule, forgotten. The app sends UUIDs (36 characters), and a unit test checks the length.
2. **A list refresh would blank the detail screen.** `EventSummaryDto` has no description or address. A plain `@Upsert` from Discover would have overwritten what the detail screen loaded. Fixed with `upsertSummaries` (it keeps those columns when `hasDetails`), and tested on real SQLite.
3. **One failed search would have frozen the Search screen.** The search is now a network call inside `flatMapLatest`. An exception escaping it would end the `uiState` flow for good. It's caught inside, and a test proves the next query still works after a 429.
4. **The recent-search behaviour changed by accident.** The rewrite first saved a query only on "Enter", and an existing test caught it. Restored: a query the server answered becomes a recent search, as before.
5. **"Free · Free · 50 seats left".** The chip repeated the price for free tickets; it now reads "Free · 50 seats left".
6. **Stale texts.** The Saved screen still said favorites are "stored locally"; About said "fake API build". Both fixed.
7. **A screen test matched 3 scrollable nodes.** Settings has two horizontal chip rows besides the list. The test now picks the list.
8. **The build pointed at another Mac's SDK.** `local.properties` (git-ignored) had `/Users/mac/...`; it was pointed at this Mac's SDK.
9. **The emulator dropped keystrokes**, and once put the password in the email field, where it showed as plain text. Typing was redone in small chunks with a screenshot after each step. The Search screen was not driven by hand; the request itself was seen in the log.

## Interview Notes

- **"How does your app refresh tokens when several requests fail at once?"** An OkHttp `Authenticator` runs on every 401. The refresh is `synchronized`; a thread that waited compares tokens and simply retries if someone else already refreshed. Measured: 4 parallel 401s, 1 refresh. The reason it matters: the server rotates refresh tokens and treats reuse as theft.
- **"How do you make a payment-like request safe to retry on a bad network?"** The client generates an idempotency key per logical request and reuses it on retry. The server stores the first answer under that key and replays it. A different request must use a new key, or the server refuses it (422).
- **"What's your caching strategy?"**
  - Server-first writes, cache-first reads, Room as a disposable cache (wiped on logout, destructive migrations).
  - The subtle part is partial responses: a list item must not erase fields only the detail has.
- **"Why are your enum fields Strings in the DTOs?"** So a newer server with a new value degrades one field instead of failing the whole response.
- **"How do you test client and server together without running both?"** Contract tests: real JSON recorded from the server, decoded by the app's own code in plain JVM tests.

## Learning Checklist

- [ ] I can explain why the refresh must be synchronized, using the measured log above
- [ ] I can explain when the app keeps the Idempotency-Key and when it makes a new one
- [ ] I can explain what `upsertSummaries` protects, and what would break without it
- [ ] I know why the cache is wiped at login AND at logout
- [ ] I can explain why the search moved to the server, and what happens offline
- [ ] I can read a recorded JSON fixture and its contract test

## Future Improvements (8B and later)

- **8B:** live "seats left" in the app (OkHttp SSE on `GET /events/{id}/live`, stopped when the screen isn't visible).
- **8B:** settings (notifications, reminder time, preferred city) synced with `/settings`; local reminders vs the server's reminders decided.
- **8B:** a notifications list from `GET /me/notifications`.
- **8B:** "load more" on long lists with `nextCursor`.
- Real push (FCM device tokens) instead of the fake provider.
- An outbound queue for offline saves/bookmarks (not bookings: those must be answered by the server).
