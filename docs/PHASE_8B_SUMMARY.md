# Phase 8B Summary: Live Seats, Settings and Notifications in the App

## Phase Goal

Finish connecting the Evently Android app (branch `feature/api-binding`) to the parts of the API that 8A left out:
- **Phase 7's live seats:** an SSE stream;
- **settings** (`/settings`);
- **the notifications the server sends** (`/me/notifications`, Phase 6);
- **cursor paging** for real: a "Load more" button (Phase 4).

**No server code changed** in 8B either. One server-side fact did matter: the demo user's **time zone**. The emulator caught the app and the server writing the same event's time differently.

## What Was Implemented (Android)

| Area | What |
| --- | --- |
| Live seats | <ul><li>`SseLiveSeatsSource`: OkHttp's `okhttp-sse` wrapped in a `callbackFlow`</li><li>`DefaultLiveSeatsRepository`: writes every update into Room, reconnects with backoff (3, 6, 12, 24, 30 s), stops on `event: closed` / 404 / 503</li><li>Event Detail and RSVP show "● Live" / "Live updates paused, retrying in 6 s"</li></ul> |
| Lifecycle | The stream is one input of the screen's `uiState` (`stateIn(WhileSubscribed(5_000))`), so it's open only while the screen is visible |
| Live client | Its own OkHttp client: 45 s read timeout (the server's keep-alive arrives every ~15 s), logging at HEADERS (BODY logging would wait for the end of a never-ending response) |
| Settings | <ul><li>Notifications, reminder time and preferred city come from `GET /settings` and change with `PATCH /settings`</li><li>Each PATCH holds only the changed field</li><li>Theme and dynamic colour stay on the phone</li><li>Account settings are cleared at logout</li></ul> |
| Notifications screen | A drawer item listing `GET /me/notifications`. Online only; unknown kinds show as "Update" |
| Load more | Discover's upcoming list pages with the server's `nextCursor` (5 per page, so the 8 demo events need two pages); a Mutex against double taps |
| Time zone | `TimeZoneSync` sends the phone's zone after login and on profile refresh, when it differs from the server's |
| Drawer fix | Schedule and Organizers removed from the drawer: they opened a fixed fake id left over from the demo data (an 8A regression) |
| Tests | <ul><li>JVM tests: 53 → **70**. New: SSE client vs MockWebServer, live status in the ViewModel, backoff, paging, settings, zone sync, Notifications, contract tests for 3 more recorded responses</li><li>instrumented tests: 24 → **25**. New: the live repository on real Room with a scripted stream</li></ul> |

## The Measurements

Emulator: Pixel 10 Pro AVD. API: one Uvicorn process, with the notification worker and the fake push provider running.

**1. Live seats on an open screen.**
- **Setup:** Event Detail for "Urban 5K Run Club" was open, with one `GET /events/{id}/live` connection (200). The screen showed 128 attendees, 22 seats left, "● Live".
- **Action:** three other demo accounts booked from the Mac, 2 s apart (12:01:25.9, 28.1, 30.2).
- **Result:**
  - The screen showed **131 attendees, 19 seats left** in the screenshot taken 2 s after the last booking. The exact delay per update wasn't measured; backend Phase 7 measured the server side at 57 ms per change.
  - The app sent **no** request for this: the numbers came over the connection already open.

**2. Reconnecting.** I stopped the API with the screen open, then started it again 9 s later:

```text
12:01:47  API stopped (graceful shutdown closes the stream) -> "Reconnecting", wait 3 s
12:01:50  GET /live   connection refused                   -> wait 6 s ("retrying in 6 s" on screen)
12:01:56  GET /live   200                                  -> "● Live" again
```

**3. The lifecycle.** I counted established TCP connections to port 8002 (the server closes idle REST connections after 5 s, so a lasting one is the stream):

| | Live connections |
| --- | --- |
| Event Detail open | 1 |
| 2 s after Home | 1 (the 5 s grace of `WhileSubscribed(5_000)`) |
| 10 s after Home | **0** |
| Back in the app | 1 |

**4. Load more.**
1. `GET /events?limit=5` returned 5 events, with a `nextCursor`.
2. "Load more" sent `GET /events?limit=5&cursor=...`, which returned 3 events and no cursor.
3. The button disappeared.

**5. PATCH bodies.**
- Reminder chip: `{"reminderMinutesBefore":30}`.
- City: `{"preferredCity":"Oakland"}`.
- Time zone: `{"timeZone":"Asia/Karachi"}`.

**6. The time-zone bug, before and after.** The same booking's confirmation, written by the server's worker:

```text
before the sync (user's zone UTC):     "Mon 07 Dec, 18:00. Your ticket is in the Tickets tab."
after  the sync (Asia/Karachi):        "Mon 07 Dec, 23:00. Your ticket is in the Tickets tab."
the app's event screen (phone zone):   "Mon, Dec 7, 11:00 PM"
```

**7. Start-up.**

| | Cold start |
| --- | --- |
| Freshly restarted emulator | 1.6 s |
| Overloaded emulator in 8A | ~10 s |

**First launch after a reinstall:** the debug app hit an ANR once.
- The ANR report (from `dumpsys dropbox`) shows the main thread **Runnable inside Compose** (composing the drawer) with 5.3 s of CPU time, while Android was still verifying and compiling the new APK's classes.
- That's slow first-run work, not a blocked thread. The next launch was normal.

## Concepts Demonstrated (Client Side)

| Concept | Where |
| --- | --- |
| A callback API as a Flow | `callbackFlow` + `trySend` + `awaitClose { eventSource.cancel() }` in `SseLiveSeatsSource` |
| Cold flows: no collector, no connection | The live stream opens on `collect`, not when `watch()` is called (a test proves it) |
| Lifecycle-aware streams | `stateIn(WhileSubscribed(5_000))` + `collectAsStateWithLifecycle` |
| Exception transparency | `.catch {}` (upstream only) instead of try/catch around `collect` with `emit` inside |
| Backoff | The same idea as the server's notification retries (Phase 6), on the phone |
| Partial updates | PATCH with one field; why a DTO with explicit nulls would clear data |
| Time zones | The server formats texts in the USER's zone; the client must keep it right |
| Cursor paging from a client | The cursor is opaque and kept in memory; a refresh starts again from page 1 |

## Data Flow: a Booking Seen Live

```text
Someone else books -> backend: UPDATE ticket_types SET sold = sold + 1 ... ; pg_notify('seats_changed', id) ; COMMIT
  -> LiveSeatsHub (one LISTEN per API process) loads ONE snapshot -> every subscriber's queue
  -> "event: seats\ndata: {...}" on the open HTTP response
Phone: EventSourceListener.onEvent (OkHttp thread) -> trySend -> DefaultLiveSeatsRepository
  -> Room UPDATE events / ticket_options -> Room Flows -> uiState -> Compose shows 19 seats
```

## Important Files (Android)

| File | What |
| --- | --- |
| `core/network/LiveSeatsSource.kt` | The SSE client (callbackFlow, okhttp-sse) |
| `data/live/DefaultLiveSeatsRepository.kt` | Reconnect loop, backoff, Room writes |
| `di/NetworkModule.kt` | `@LiveClient`: why 45 s and HEADERS |
| `feature/eventdetail/EventDetailViewModel.kt` | The stream as part of `uiState` (lifecycle) |
| `data/settings/DefaultSettingsRepository.kt` | Phone vs server settings, one-field PATCH |
| `data/profile/TimeZoneSync.kt` | The time-zone fix |
| `data/event/DefaultEventRepository.kt` | Cursor paging with a Mutex |
| `feature/inbox/*` | The Notifications screen |

## Problems Found and Fixed During This Phase

1. **The server and the app disagreed about an event's time.** The confirmation said 18:00; the app said 11:00 PM.
   - **Cause:** the server writes notification texts in the user's time zone, and the demo user's zone was still UTC. Only sign-up sent the phone's zone.
   - **Fix:** `TimeZoneSync`, verified with a second booking ("23:00").
   - SpendWise 8B had the same lesson with month boundaries.
2. **The drawer's Schedule and Organizers were broken since 8A.** They opened `event-android-builders`, an id from the fake data that the server has never heard of. They're no longer in the drawer; both screens are reached from an event.
3. **Exception transparency.** The first version of the reconnect loop wrapped `collect { emit(...) }` in try/catch. That would also swallow errors thrown by the screen collecting the flow, which Kotlin forbids. Replaced with `.catch {}`, which sees only upstream errors.
4. **A test that checked the wrong moment.** The fake live repository recorded `watch()` calls, so "no connection without a visible screen" failed. The real flow connects only when COLLECTED; the fake now records on collection, as the real one behaves.
5. **The environment, twice:**
   - Postgres had stopped (restarted with `open -a Postgres`).
   - The emulator disappeared mid-session under memory pressure (restarted). The System UI also showed "not responding" once.
6. **Avoided, not observed:** BODY-level HTTP logging on the live client would have held every update back forever. The live client logs HEADERS only. This one came from knowing how `HttpLoggingInterceptor` reads bodies, not from a failure seen here.

## Interview Notes

- **"How would you show live data in a mobile app?"**
  - Server-Sent Events (one-way, plain HTTP, simple reconnect logic) rather than WebSockets, when only the server talks.
  - Write updates into the local database so every screen observing it updates.
  - Keep the connection only while visible: `WhileSubscribed`.
  - Reconnect with backoff.
- **"What breaks with long-lived HTTP responses?"**
  - Read timeouts (fixed with server keep-alives plus a longer client timeout).
  - Body-logging interceptors.
  - Proxies that buffer (the server sends `X-Accel-Buffering: no`).
  - Graceful shutdowns that wait forever (backend Phase 7).
- **"How do you PATCH with kotlinx.serialization?"** Build a JsonObject with only the changed fields, or configure the DTO not to send nulls. Otherwise null means "clear it".
- **"Where do user settings live?"** Device-specific ones (theme) on the device; ones the server acts on (notification preferences, reminder times, time zone) on the server.

## Learning Checklist

- [ ] I can explain why the live updates go into Room instead of straight to the screen
- [ ] I can explain what `WhileSubscribed(5_000)` does to the connection, with the measured table
- [ ] I can explain the two settings on the live OkHttp client
- [ ] I can explain exception transparency and why `.catch` fixes it
- [ ] I can explain the 18:00 vs 23:00 bug and its fix
- [ ] I can explain why "Load more" keeps the cursor in memory and what a refresh does to it

## Future Improvements

- Real push (FCM): register the device token so the server's reminders reach the phone even when the app is closed. Today they go to the fake provider, and the phone's own WorkManager reminders remain.
- "Load more" on search results and saved events (only Discover pages today).
- Live seats on Discover cards too (one stream per visible event, or a multi-event stream on the server).
- An offline queue for saves and bookmarks.
