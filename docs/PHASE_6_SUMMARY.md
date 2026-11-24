# Phase 6: Notifications and Background Work

## Phase Goal

Tell people things at the right moment without making requests wait on a third-party service:
- "you're going";
- "starting in an hour";
- "this event was cancelled".

The async lesson is **fan-out**: sending hundreds of slow network calls concurrently from one thread, with a limit, timeouts and retries. That's the same shape as calling an LLM API for hundreds of documents. The design lessons are the **outbox pattern**, **at-least-once delivery** and **graceful shutdown**.

## What Was Implemented

**The outbox:** a `notifications` table that is also the user's inbox.
- **Kinds:** `RSVP_CONFIRMED`, `EVENT_REMINDER`, `EVENT_CANCELLED`.
- **Statuses:** `PENDING → SENDING → SENT`, or back to `PENDING` (retry), or `FAILED` / `SKIPPED`.
- **Columns:**
  - `due_at`, `attempts`;
  - `locked_until` (a **lease**);
  - `last_error`;
  - the rendered `title` / `body`;
  - a unique `dedupe_key`, so the same notification can never be queued twice.
- A **partial index** on the PENDING rows by `due_at` (the worker's polling query).

**Queued in the same transaction as the business action** (no network in requests):
- Booking queues a confirmation (due now) and a reminder (60 minutes before the start, if that's still ahead). A failed booking (`SOLD_OUT`) rolls them back too.
- Cancelling an event queues one message per active ticket holder in **one** `INSERT ... SELECT`.

**The worker** (`app/services/notification_worker.py`): one run =
1. **Claim:** `UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED LIMIT 50)`, then set `SENDING` + a 60 s lease and **commit**.
2. **Decide:**
   - load each row with its event, ticket and user in one query, then release the connection;
   - check the message is **still true**: a reminder for a cancelled ticket or event, or one arriving too late, is SKIPPED;
   - render the text in the **user's time zone**.
3. **Send, with no transaction or connection held:**
   - every push concurrently in a `TaskGroup`, at most **20 in flight** (`Semaphore`);
   - each with its own deadline (`asyncio.timeout`);
   - each catches its own errors, so one failure doesn't cancel the rest.
4. **Record** in one short transaction:
   - SENT;
   - or retry with **exponential backoff + jitter** (2 s, 4 s, 8 s ... + random);
   - FAILED after 5 attempts;
   - SKIPPED.

A late result can't overwrite a row another worker has taken over (`WHERE status = 'SENDING'`).

**Delivery is at least once.** Every push carries the notification id as an `Idempotency-Key`, and the provider drops repeats.

**Where the worker runs:**
- **inside the API**, as an asyncio task started in the lifespan (`NOTIFICATION_WORKER_ENABLED=true`), stopped gracefully on shutdown;
- **or as its own process**: `python -m scripts.run_worker`. It handles SIGINT and SIGTERM by setting an `asyncio.Event` and finishing the current batch.

**A fake push provider** (`app/fakes/push_provider.py`, `uvicorn app.fakes.push_provider:app --port 8003`):
- configurable latency and failure rate;
- idempotent;
- counters for requests, duplicates and the peak number of requests in flight.

Tests use it in memory through `ASGITransport`.

**`GET /me/notifications`:** the inbox, showing what was actually sent.

**Tests:** 128 (15 new).

## The Measurements

**1. Fan-out** (`python -m scripts.notification_fanout_demo`: 100 messages, the provider takes 0.1 s per message)

| Concurrency limit | Time | Peak requests in flight at the provider |
| --- | --- | --- |
| 1 (one after another) | **10.36 s** | 1 |
| 5 | 2.12 s | 5 |
| 20 (the default) | **0.58 s** | 20 |
| 50 | 0.29 s | 50 |
| 100 | **0.16 s** | 100 |

The same work on **one thread**, holding no database connection while waiting. The peak column shows the Semaphore is respected exactly.

**2. A flaky provider** (30% of requests fail, `--failure-rate 0.3`)

| Concurrency | Time | Delivered | Requests (incl. retries) |
| --- | --- | --- | --- |
| 1 | 15.21 s | **100 / 100** | 143 |
| 20 | 2.17 s | **100 / 100** | 143 |

**3. Proving the claim** (Phase 3's rule: remove the protection, watch the test fail)

| Experiment | Result |
| --- | --- |
| `FOR UPDATE SKIP LOCKED` removed from the claim | two workers: **100 sends for 60 messages, 40 duplicates** (the provider's idempotency still kept users from seeing them twice: a second line of defense) |
| Restored | 60 messages, 60 sends |

**4. End to end, over real HTTP** (API with the worker on 8002, fake provider on 8003)
- Booked as `attendee@evently.app`; the push arrived **1.5 s** later (the worker polls every 2 s), and `GET /me/notifications` showed it.
- Stopping the API logged "Notification worker stopped." after the batch.
- The test ticket and its rows were removed afterwards.

## Backend Concepts Demonstrated

- **The transactional outbox:** never call a third party inside a transaction, never lose a message
- **A job queue in PostgreSQL:**
  - `FOR UPDATE SKIP LOCKED`;
  - **leases** for crashed workers;
  - a partial index on pending rows.
- **At-least-once delivery + idempotent receivers** (the provider dedupes by key)
- **Re-checking at send time:** the outbox row is an intention, not a fact
- **Async fan-out:**
  - `TaskGroup` + `Semaphore` + `asyncio.timeout`;
  - errors as return values so one failure doesn't cancel the group.
- **Retries:** exponential backoff with jitter, a maximum number of attempts, a FAILED state
- **Background work:** an asyncio task in the lifespan vs a separate worker process
- **Graceful shutdown:** a stop event, a grace period, and `cancel()` only as a last resort; asyncio signal handlers
- **A fake external service** for honest tests and demos (latency, failures, counters)

## Data Flow

```text
POST /events/{id}/rsvp                                (the request, Phase 5 + 6)
  ... claim seat, INSERT ticket ...
  INSERT notifications (RSVP_CONFIRMED, due now)       ┐ same transaction:
  INSERT notifications (EVENT_REMINDER, due start-60m) ┘ all or nothing
  COMMIT  -> 201 to the app (no push sent yet, no waiting on anyone)

NotificationWorker.run_forever                        (a task in the API, or scripts/run_worker.py)
  every 2 s (or at once after a full batch):
  1. UPDATE ... SET status='SENDING', locked_until=now()+60s, attempts+1
       WHERE id IN (SELECT ... WHERE due, LIMIT 50 FOR UPDATE SKIP LOCKED)    COMMIT
  2. SELECT notifications JOIN events JOIN users LEFT JOIN tickets           (connection released)
     still true? render title/body in the user's time zone
  3. TaskGroup: 50 x [Semaphore(20) -> asyncio.timeout(5) -> POST /v1/messages
                      Idempotency-Key: <notification id>]                     (~0.2 s per 20)
  4. UPDATE each: SENT | PENDING + backoff | FAILED | SKIPPED                 COMMIT
```

## Important Files

- `app/models/notification.py`: the outbox explained
- `app/repositories/notification_repository.py`: `claim_due` (SKIP LOCKED + lease), the bulk `INSERT ... SELECT`
- `app/services/notification_worker.py`: the four steps, `render`, backoff, fan-out
- `app/core/push.py`: the shared HTTP client; `app/fakes/push_provider.py`
- `app/main.py` (the lifespan task, graceful shutdown), `scripts/run_worker.py` (signals)
- `tests/test_notifications.py`, `scripts/notification_fanout_demo.py`

## Problems Found and Fixed During This Phase

1. **Test fixtures that didn't close their HTTP clients**, plus an empty fixture, in my first version. Rewritten as one async fixture that closes every client. `make_users` moved to `conftest.py`.
2. **The fan-out demo stopped too early with a flaky provider** (95 and 98 of 100 delivered). It stopped when a run claimed nothing, but failed messages were still waiting out their backoff. It now stops only when nothing is pending, and all 100 arrive.
3. **An experiment's output was hidden by my own `grep`.** I reran it showing the full assertion (100 sends for 60 messages) instead of guessing.
4. **PostgreSQL had stopped again** between sessions (`open -a Postgres`).

## Interview Notes

- *"How do you send an email/push when an order is placed, reliably?"*
  - The transactional outbox: write the message to a table in the order's transaction.
  - A worker delivers it, retrying with backoff.
  - Never call the third party inside the transaction, and never "commit then send" with nothing to recover a crash in between.
- *"Exactly-once delivery?"*
  - Not across a network.
  - You get at-least-once (retries) and make the receiver idempotent: dedupe by a key.
  - Here, the notification id.
- *"How do several workers share a queue in PostgreSQL?"*
  - `FOR UPDATE SKIP LOCKED` in the claim.
  - A lease (`locked_until`) so a crashed worker's rows come back.
  - Commit the claim before doing slow work.
- *"Send 10,000 notifications fast in Python?"*
  - `asyncio` fan-out: a `TaskGroup` + `Semaphore` (a concurrency limit) + per-call timeouts + one shared HTTP client.
  - Measured: 100 × 0.1 s went from 10.4 s to 0.16 s.
  - The limit protects the provider and your connection pool.
- *"Why backoff with jitter?"* So a struggling service gets less traffic, not more, and so thousands of failed messages don't all retry at the same instant.
- *"How do you shut down a worker safely?"*
  - Signal it to stop taking new work.
  - Let the current batch finish (with a grace period).
  - Only then cancel.
  - Anything still claimed comes back through the lease.

## Learning Checklist

- [ ] Run `python -m scripts.notification_fanout_demo` and explain each row
- [ ] Remove `.with_for_update(skip_locked=True)`, run `pytest -k two_workers`, read the counts, and put it back
- [ ] Start the provider (`uvicorn app.fakes.push_provider:app --port 8003`) and `python -m scripts.run_worker`, book a seat in Swagger, and watch `http://127.0.0.1:8003/v1/messages`
- [ ] Make the provider flaky (`POST /v1/config {"latencySeconds": 0.3, "failureRate": 0.5}`) and watch the retries in the worker's log
- [ ] Press Ctrl+C on the worker during a batch and explain the last log lines
- [ ] Explain why `_send_one` returns errors instead of raising them inside the TaskGroup
- [ ] Explain why a reminder is checked again when it's sent, not only when it's queued

## Future Improvements

- **Phase 7:**
  - per-user notification settings (`notificationsEnabled`, reminder time, preferred city);
  - live seats with Server-Sent Events;
  - several Uvicorn workers.
- **Phase 8:** real device tokens from the Android app (FCM). The fake provider takes a user id instead.
- **Waking the worker at once** with PostgreSQL `LISTEN/NOTIFY`, instead of polling every 2 s.
- **Cleaning up** old SENT/SKIPPED rows and old idempotency keys (a scheduled job).
- **A daily "upcoming events" summary** (from the app's spec).
