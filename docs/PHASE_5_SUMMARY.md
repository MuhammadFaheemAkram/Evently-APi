# Phase 5: RSVPs and Tickets (No Overselling)

## Phase Goal

Let users book seats, see and cancel their tickets, and let organizers check people in at the door. The core lesson is **concurrency on shared data**: when hundreds of people book the last seats at the same moment, never sell more seats than exist, and never lose count. Plus making a mobile app's **retries** safe.

## What Was Implemented

**Tables** (one migration, downgrade tested)
- `tickets`:
  - user, event, ticket type;
  - status `REGISTERED` / `CHECKED_IN` / `CANCELLED`;
  - attendee note;
  - a random **QR code** (unique, stored in plain text);
  - `cancelled_at` / `checked_in_at`, with CHECKs tying each status to its timestamp.
- **Partial unique index** `(user_id, event_id) WHERE status <> 'CANCELLED'`: one ACTIVE ticket per user per event. Booking again after cancelling is allowed.
- `idempotency_keys`: primary key `(user_id, key)`, a hash of the request, and the stored response (JSONB).
- Every foreign key on `tickets` is NO ACTION: tickets are records, never deleted.

**Booking:** `POST /events/{eventId}/rsvp` `{ticketTypeId, attendeeNote?}`, one transaction:
1. **Idempotency-Key** header: claim it, or replay the stored response (`Idempotent-Replayed: true`).
2. The event must be published (404) and not started (`REGISTRATION_CLOSED`).
3. The ticket type must belong to this event (422).
4. A friendly "already registered?" check (`ALREADY_REGISTERED`).
5. **`UPDATE ticket_types SET sold = sold + 1 WHERE id = ? AND sold < capacity`**: no row means `SOLD_OUT`.
6. INSERT the ticket. The partial unique index is the real guard against double taps; on a violation the whole transaction rolls back, seat included.
7. Store the response under the key, then commit.

**New 409 codes** the app can switch on: `SOLD_OUT`, `ALREADY_REGISTERED`, `REGISTRATION_CLOSED`.

**My tickets:**
- `GET /me/tickets?when=upcoming|past`, `GET /me/tickets/{id}`:
  - each ticket includes a copy of its event;
  - `meetingUrl` appears **only here**, for an active ticket of a published event.
- `POST /me/tickets/{id}/cancel`:
  - gives the seat back;
  - **idempotent**: a second cancel returns the ticket unchanged and doesn't release the seat twice;
  - not after the event starts, and not once checked in.

**Organizers:**
- `POST /organizer/check-in` `{code}`:
  - only their own events (another organizer's code → 404);
  - opens 2 hours before the start;
  - idempotent: a second scan → 200 with `alreadyCheckedIn: true`.
- `GET /organizer/events/{id}/attendees`.

**Flags and filters left over from Phase 4:**
- `isRsvped` on every event, one query per page;
- `GET /events?rsvped=true|false` (needs login).

**Tools:**
- `scripts/booking_load_test.py`: hundreds or thousands of users book one event over real HTTP. It reports the result counts, latency and the database's own count, then cleans up.
- `tests/test_booking_strategies.py`: three ways of taking a seat, raced against each other.

**Tests:** 113 (21 new).

## The Measurements

**1. Three ways to take a seat** (`tests/test_booking_strategies.py`: 20 people, 5 seats, one connection each)

| Strategy | People told "you got a seat" | `sold` counter | Correct? |
| --- | --- | --- | --- |
| Naive: read `sold` in Python, check it, write `sold + 1` | 20 | far below 20 | ❌ oversold, and a **lost update** |
| `SELECT ... FOR UPDATE`, then check and write | 5 | 5 | ✅ (people take turns holding the lock) |
| One `UPDATE ... WHERE sold < capacity` (the app) | 5 | 5 | ✅ (one statement, no window) |

`CHECK (sold <= capacity)` **can't** catch the naive bug: the counter itself never goes above capacity. It's simply wrong.

**2. Proving the real tests can fail** (Phase 3's rule)

| Experiment | Result |
| --- | --- |
| `claim_seat` replaced with the naive version | `test_100_people_10_seats`: **98** and then **94** people got a ticket for 10 seats |
| The partial index made non-unique | `test_a_double_tap_books_once`: **two** tickets for one user |

Both were restored afterwards.

**3. Over real HTTP** (`scripts/booking_load_test.py`; one Uvicorn process on this Mac)

| Users / seats | Client | Result | Time | Bookings/s |
| --- | --- | --- | --- | --- |
| 500 / 50 | 1 process | 50 × 201, 450 × SOLD_OUT, sold = tickets = 50 | 4.75 s | 105 |
| 1,000 / 100 | 1 process | 100 / 900, sold = tickets = 100 | 12.2 s | 82 |
| 1,000 / 100 | **4 processes** | 100 / 900, sold = tickets = 100 | **2.64 s** | **379** |
| 1,000 / 100 | 8 processes | same | 2.85 s | 351 |
| 2,000 / 2,000 | 8 processes | 2,000 × 201, sold = tickets = 2,000 | 7.20 s | 278 |
| 1,000 / 100 | 1 connection per request | **619 connections refused** by the OS, the rest correct | | |

Correct in every run: no oversell, and the counter always equals the number of tickets.

What limits the speed (each step measured):
1. **First, the test client.** One Python process with httpx managed ~80–380 requests/s. ApacheBench (written in C) got **2,375/s** from `/health` and **1,048/s** from event detail, where httpx got 378/s and 179/s. Splitting the client over 4 processes raised bookings from 82/s to 379/s. 8 processes didn't help, so after that the server was the limit.
2. **Then, the server's single CPU core.** During 3,000 bookings in 11.1 s, the Uvicorn process used **9.8 s of CPU** (~88% of one core): about 3.3 ms of Python work per booking. Not the row lock, and not PostgreSQL. More speed = more worker processes (Phase 7).
3. **The operating system.** macOS's `kern.ipc.somaxconn = 128` limits how many new connections can wait to be accepted, so 1,000 brand-new connections at once got "connection refused". Reusing a pool of connections (as a load balancer does) avoids it.

## Backend Concepts Demonstrated

- **Atomic conditional updates** vs read-modify-write; the lost update anomaly; pessimistic locking
- **Partial unique indexes** as business rules ("one active ticket")
- **One transaction per business action**: all or nothing, including rollback after an IntegrityError
- **Idempotency keys:**
  - claim-first inside the transaction;
  - concurrent retries wait on the key's INSERT;
  - only successes are stored;
  - the same key with a different body → 422.
- **Idempotent state changes** (cancel, check-in) that are safe to repeat
- Error codes designed for a mobile client (`SOLD_OUT` vs `ALREADY_REGISTERED`)
- **Load testing honestly:** check the client first, measure CPU seconds, know the OS limits

## Data Flow

```text
POST /api/v1/events/{id}/rsvp   Authorization: Bearer …   Idempotency-Key: 4f1c…   {"ticketTypeId": "…"}
  get_current_user                                       SELECT users
  BEGIN (implicit, first statement)
  INSERT INTO idempotency_keys … ON CONFLICT DO NOTHING RETURNING key
      └─ conflict? -> SELECT the stored response -> 201 replay (Idempotent-Replayed: true)
  SELECT events + selectinload ticket_types               404 / REGISTRATION_CLOSED / 422
  SELECT tickets WHERE user AND event AND active          ALREADY_REGISTERED
  UPDATE ticket_types SET sold = sold + 1
      WHERE id = ? AND sold < capacity RETURNING id       no row -> SOLD_OUT (everything rolls back)
      (this row stays LOCKED until COMMIT: the next booking of this type waits here)
  INSERT INTO tickets …                                   unique violation -> ROLLBACK -> ALREADY_REGISTERED
  UPDATE idempotency_keys SET response_status = 201, response_body = {...}
  COMMIT                                                  seat + ticket + key, together
```

## Important Files

- `app/repositories/ticket_repository.py`: `claim_seat` (the module note), `claim_idempotency_key`
- `app/services/booking_service.py`: the 7 steps, idempotent cancel
- `app/models/ticket.py`: partial unique index, ticket code, idempotency keys
- `app/services/organizer_event_service.py`: `check_in`, `list_attendees`
- `app/api/routes/events.py` (the RSVP route, replay response), `me.py` (tickets), `organizer.py` (check-in)
- `tests/test_booking.py`, `tests/test_booking_strategies.py`, `scripts/booking_load_test.py`

## Problems Found and Fixed During This Phase

1. **PostgreSQL had stopped** between sessions (all 92 tests errored). Started Postgres.app.
2. **An edit script with a quoting mistake.** Python rejected it before running anything, so nothing was half-applied. Rewritten to read the code from separate files.
3. **A test bug:** three events without an explicit organizer each tried to create the default organizer (a unique name).
4. **The load-test client was the bottleneck** (see above), measured with ApacheBench and fixed with several client processes.
5. **1,000 simultaneous connections refused** by macOS's 128-connection accept queue. The script now uses a connection pool (`--connections`) and counts network errors instead of crashing.
6. **The load test's first version deleted users while their requests were still running.**
   - One connection error ended `asyncio.gather`, and the clean-up in `finally` ran while the other requests continued; the server log showed them getting 401.
   - It's the Phase 4 lesson (gather doesn't cancel the others) in a new place. Errors are now caught per request.
7. **The zsh word-splitting trap again** (`$args` passed as one argument); `${=args}` splits it.

## Interview Notes

- *"How do you prevent overselling?"*
  - Make "check and take" one atomic step: `UPDATE ... SET sold = sold + 1 WHERE sold < capacity`, then look at the row count.
  - Or lock the row (`SELECT ... FOR UPDATE`) before checking.
  - Back it with a CHECK constraint.
  - Never read in Python and write back: that's the lost update.
- *"What's a lost update?"* Two transactions read the same value, each computes a new one, and the second write silently overwrites the first. Measured here: 20 "successful" bookings, counter = 1.
- *"Optimistic or pessimistic locking?"*
  - Pessimistic (`FOR UPDATE`) makes others wait.
  - Optimistic (a version column, retry on conflict) makes others retry.
  - A conditional UPDATE is the simplest when the rule fits in a WHERE clause.
- *"How do idempotency keys work?"*
  - The client sends a unique key per action and the same key on retry.
  - The server stores the result with the key in the same transaction and replays it.
  - Concurrent retries serialize on the key's unique constraint.
  - Stripe's API popularised it.
- *"Why can't cancel just be 'set CANCELLED and give the seat back'?"* Run twice, it gives the seat back twice. Lock the row, and make the second call a no-op.
- *"Your load test says 80 requests/s. Is the server slow?"*
  - Check the client first (here it was): try a C tool (`ab`, `wrk`) or more client processes.
  - Then measure the server's CPU seconds.
  - One Python process ≈ one core; scale with workers.

## Learning Checklist

- [ ] Read `claim_seat` and explain why it needs no SELECT first
- [ ] Run `pytest tests/test_booking_strategies.py -v` and explain why the naive test *expects* overselling
- [ ] Replace `claim_seat` with a read-then-write, run `pytest -k 100_people`, and put it back
- [ ] Start the server and run `python -m scripts.booking_load_test --processes 1`, then `--processes 4`; explain the difference
- [ ] Run `ab -n 2000 -c 100 http://127.0.0.1:8002/health` and compare with Phase 1's numbers
- [ ] In Swagger, book as `attendee@evently.app` twice with the same `Idempotency-Key`, then with a different body
- [ ] Explain what happens when two retries with the same key arrive at the same moment

## Future Improvements

- **Phase 6:** an "RSVP confirmed" notification and reminders via an outbox written in this same transaction; cancelling an event notifies every ticket holder
- **Phase 7:**
  - several Uvicorn workers (the measured limit is one CPU core);
  - live "seats left";
  - rate limiting on booking.
- **A waiting list** when sold out.
- **Deleting old idempotency keys**, for example after 24 hours (a worker job).
- **The demo seed data** sets `sold` counts with no tickets behind them. Fine for the demo, but real data should only ever change `sold` through bookings.
