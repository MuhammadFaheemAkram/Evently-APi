# Learning Notes

Concepts collected across all phases, like SpendWise's notes. Each section says which phase introduced it.
The big sync-vs-async explainer was written before Phase 1. Its section 11 now has the numbers Phase 1 **measured**.

---

## Sync vs Async: The Big Picture (Before Phase 1)

### 1. The real problem: waiting

A typical API request does very little computing. Most of its time is spent **waiting**:

```text
POST /events/{id}/rsvp                       time
  parse JSON, check token              CPU   ~0.2 ms
  SELECT + UPDATE in PostgreSQL        wait  ~3 ms      (network + disk on the DB server)
  call the push-notification service   wait  ~300 ms    (someone else's server)
  build the response                   CPU   ~0.1 ms
                                             --------
                                             ~300 ms, of which ~0.3 ms is real work
```

The CPU is idle for 99.9% of that request. Sync and async are two answers to one question:
**what does the server do while a request waits?**

- **Sync:** the request keeps a whole **thread**, which just sits there blocked.
- **Async:** the request **steps aside** (`await`), and the same thread serves other requests until the answer arrives.

Restaurant analogy:
- A sync waiter takes your order, then stands at the kitchen door until your food is ready. To serve 40 tables at once you need 40 waiters.
- An async waiter takes your order, hands it to the kitchen, serves other tables, and comes back when the kitchen rings the bell. One waiter, many tables.

Android analogy, the most useful one for you:
- **Sync** is like calling a blocking network function on a background thread from a thread pool. It works, but each call holds a thread.
- **Async** is like coroutines on **one** thread (picture everything on `Dispatchers.Main`). `suspend` points let other work run while you wait. The same rule applies: **block that one thread and everything freezes.** On Android that is an ANR. On an async server, every user's request stops.

### 2. How Evently would look in the sync way (SpendWise style)

```python
# SYNC: one request = one thread, from the first line to the last.
import requests                     # blocking HTTP library
from sqlalchemy.orm import Session  # blocking database session


@router.post("/events/{event_id}/rsvp")
def rsvp(event_id: UUID, db: Session = Depends(get_db)):     # plain "def"
    ticket = book_seat(db, event_id)                          # thread waits ~3 ms for PostgreSQL
    requests.post(PUSH_URL, json={...}, timeout=5)            # thread waits ~300 ms
    requests.post(EMAIL_URL, json={...}, timeout=5)           # waits ANOTHER ~300 ms (one after the other)
    return ticket                                             # ~600 ms, thread busy the whole time
```

How a sync FastAPI server serves many users (exactly what SpendWise does):

```text
            ┌── thread 1 ── request A (waiting for push service) ──────────┐
uvicorn ────┼── thread 2 ── request B (waiting for PostgreSQL) ──┐          │
(1 process) ├── ...                                               │          │
            └── thread 40 ── request Z                            │          │
            request #41 → waits in a queue until a thread is free
```

- FastAPI runs every `def` endpoint (and every `def` dependency) in a **thread pool of 40 threads**.
- 40 requests can wait at the same time, in parallel. Sync is **not** "one user at a time" (the common misconception from SpendWise's notes).
- To serve more, you add threads, or processes (`uvicorn --workers 4` = 4 × 40 threads, each process with its own connection pool).
- Python threads don't run Python code in parallel (the **GIL**, in the standard CPython build). That's fine here: a thread waiting for I/O releases the GIL, so threads are good at waiting and bad at computing.

How you'd send the push and the email **at the same time** in sync code: more threads by hand.

```python
from concurrent.futures import ThreadPoolExecutor

with ThreadPoolExecutor(max_workers=2) as pool:     # 2 MORE threads for this one request
    push = pool.submit(requests.post, PUSH_URL, json={...}, timeout=5)
    email = pool.submit(requests.post, EMAIL_URL, json={...}, timeout=5)
    push.result()
    email.result()                                   # ~300 ms instead of ~600 ms
```

This works, but every waiting call costs a whole OS thread. Cancelling and timeouts are awkward, and the thread count multiplies quickly.

### 3. Disadvantages of sync (where it hurts)

| Problem | What happens in Evently, sync style |
| --- | --- |
| **The thread count limits throughput, even when the CPU is idle** | Each RSVP holds a thread for ~600 ms. 40 threads ÷ 0.6 s ≈ **66 RSVPs per second per process**, while the CPU does almost nothing. Rough arithmetic, measured in Phase 1. |
| **A slow outside service takes the whole server down** (cascading failure) | The push service hangs and every call waits its 5 s timeout. Within seconds all 40 threads are stuck in `requests.post`. Now even `GET /events` and `/health`, which never call the push service, queue behind them. |
| **Long-lived connections need one thread each** | Live "seats left" (Phase 7) keeps a connection open per phone. 1,000 phones watching = 1,000 threads, or with 40 threads the 41st phone never gets in. |
| **Fan-out is clumsy** | "Event cancelled" must notify 2,000 ticket holders. One by one at 300 ms = 10 minutes. With threads it's a hand-made thread pool, plus rate limits and retries. |
| **Pool sizing is tied to threads** | SpendWise's deadlock: the pool had 15 connections, the server had 40 threads, and nothing could be freed (`pool_size + max_overflow >= threads`). |
| **Memory and switching cost** | Each thread has its own stack, and the OS switches between them. Fine for 40, costly for thousands. |

### 4. Advantages of sync (to be fair)

- Simpler: normal functions, readable stack traces, easy debugging.
- **Every library works**, because most Python libraries are blocking (`requests`, `psycopg` sync, most SDKs).
- SQLAlchemy lazy loading just works.
- One blocking mistake slows **one** thread, not the whole server.
- For a CRUD API whose only waiting is a fast local database, the difference is small. **SpendWise was right to be sync.**

### 5. How async works

```python
# ASYNC: the request steps aside at every "await".
import asyncio
import httpx                                           # async HTTP library
from sqlalchemy.ext.asyncio import AsyncSession        # async database session


@router.post("/events/{event_id}/rsvp")
async def rsvp(event_id: UUID, db: AsyncSession = Depends(get_db)):   # "async def"
    ticket = await book_seat(db, event_id)             # suspends; the loop serves others meanwhile

    # Two calls at the SAME time, no extra threads.
    async with asyncio.TaskGroup() as group:           # structured concurrency (Python 3.11+)
        group.create_task(http.post(PUSH_URL, json={...}))
        group.create_task(http.post(EMAIL_URL, json={...}))
    # Leaving the "async with" waits for both. If one fails, the other is cancelled.

    return ticket                                      # ~300 ms; and while it waited, this
                                                       # one thread served hundreds of other requests
```

(In the real Evently the notifications go through an **outbox** and a worker (Phase 6), not inside the request. Here they only illustrate waiting.)

The **event loop** is one thread running a simple cycle:

```text
loop forever:
    run every task that is ready, until it reaches an "await" on something not finished yet
    ask the OS: "which sockets got data?"          (one cheap system call for ALL connections)
    mark the tasks waiting on those sockets as ready
```

- `async def` makes a **coroutine function**. Calling it doesn't run it; it creates a coroutine object.
- `await` runs it, and **suspends here** if it has to wait. This is **cooperative** multitasking: a task only gives up the thread at an `await`. Nothing can interrupt it in the middle of normal code.
- One loop uses **one CPU core**. For more cores, run several processes (`--workers`), as with sync.
- A waiting coroutine costs a small Python object (a few KB), not a thread. So 10,000 waiting requests or open connections are fine.

### 6. Python asyncio ↔ Kotlin coroutines

| Python | Kotlin | Note |
| --- | --- | --- |
| `async def load()` | `suspend fun load()` | |
| `await load()` | `load()` inside a coroutine | Python marks every suspension point explicitly; Kotlin doesn't |
| the event loop (one thread) | a single-threaded dispatcher, like `Dispatchers.Main` | |
| `asyncio.create_task(f())` | `scope.launch { f() }` | Keep a reference to the task, or it can be garbage-collected |
| `await asyncio.gather(a(), b())` | `awaitAll(async { a() }, async { b() })` | |
| `async with asyncio.TaskGroup() as g:` | `coroutineScope { }` | Structured concurrency: one child fails → the others are cancelled |
| `async with asyncio.timeout(5):` | `withTimeout(5_000) { }` | |
| `asyncio.Semaphore(10)` | `Semaphore(10)` (kotlinx.coroutines.sync) | "At most 10 at once": Phase 6 fan-out |
| `await asyncio.to_thread(f)` | `withContext(Dispatchers.IO) { f() }` | Move blocking or CPU work off the loop |
| `asyncio.CancelledError` | `CancellationException` | Never swallow it: re-raise after cleanup |
| `time.sleep(1)` inside `async def` | `Thread.sleep(1000)` on the main thread | ANR on Android; **the whole server freezes** here |
| forgetting `await` → `RuntimeWarning: coroutine '…' was never awaited`, and the code silently didn't run | impossible in Kotlin | Python's most common async bug |

### 7. Disadvantages of async (the price)

1. **One blocking call freezes everyone.** In an `async def`, `time.sleep(1)`, `requests.get(...)`, a sync database driver, or heavy CPU work (Argon2 password hashing, big JSON, image resizing) holds the only thread. Every other request waits. 10 requests that each `time.sleep(1)` take ~10 s in total instead of ~1 s. The Phase 1 lab shows this.
   - **Fix:** use the async version of the library (`httpx`, `asyncpg`), or `await asyncio.to_thread(blocking_function)`.
2. **"Function colouring".** `await` only works inside `async def`, so async spreads upward: the route, the service, the repository and the database call all become async. Libraries must have async versions.
3. **SQLAlchemy changes:**
   - **No lazy loading.** Touching `event.organizer` when it isn't loaded would need a hidden database call, and there is no `await` there. You get `MissingGreenlet`. Load relationships up front (`selectinload`) and set `lazy="raise"` so mistakes fail loudly.
   - **`expire_on_commit=False`.** Otherwise reading an attribute after `commit()` triggers that same hidden reload.
   - **An `AsyncSession` is not safe to share between concurrent tasks.** Never `gather()` two queries on one session (one connection runs one query at a time anyway). Parallel queries need separate sessions.
4. **Harder debugging.** Stack traces go through the loop; a forgotten `await` fails silently; one slow task shows up as "everything is slow".
5. **Testing needs care.**
   - An async test plugin;
   - `httpx.AsyncClient` instead of `TestClient`;
   - engines and connections tied to the event loop they were created on ("attached to a different loop" errors).
6. **No gain for CPU-bound work.** Async helps with waiting, never with computing.

### 8. What async does NOT change

- **A single request is not faster.** One RSVP takes the same ~3 ms of database time either way. Async gives **more requests waiting at once per process**, not lower latency for one.
- **The database is still the limit.**
  - With sync, the bottleneck is threads (40). With async it moves to **database connections**: 1,000 requests that each need a connection mean 980 wait for the pool (`pool_timeout`).
  - PostgreSQL allows 100 connections by default, shared by every process. Beyond that you need a connection pooler (PgBouncer).
- **Rule for both:** don't hold a database transaction open while calling a slow outside service. Commit first, then call, or use an outbox (Phase 6).

### 9. FastAPI's rule: `def` or `async def`?

| Endpoint body | Use | FastAPI runs it |
| --- | --- | --- |
| Only async calls (`await db...`, `await httpx...`) | `async def` | On the event loop |
| Blocking calls (sync driver, `requests`, a blocking SDK) | `def` | In the 40-thread pool, safely |
| **Blocking calls inside `async def`** | ❌ never | On the loop, and freezes it |
| A little CPU work (validation, small JSON) | either | |
| Heavy CPU work | `async def` + `await asyncio.to_thread(...)` (or a worker process) | |

Evently is async from top to bottom, so nearly everything is `async def`. The exceptions are explicit: Argon2 in Phase 2, via `to_thread`.

### 10. Why this matters for AI engineering

An LLM call takes **seconds**, not milliseconds. A typical AI endpoint does several of them, plus vector-database lookups and tool calls. Often it also **streams** tokens to the phone.

- **Sync:** each user holds a thread for 5–30 s, and 40 users fill the server.
- **Async:** thousands of users can wait at once on one process. Concurrent calls (`TaskGroup`), limits (`Semaphore`), timeouts and streaming (Server-Sent Events, Phase 7) are the everyday tools.

That's why the official LLM SDKs ship async clients, and why Evently practises async first on ordinary data.

### 11. The Phase 1 lab: predicted vs measured

A dev-only `/lab` router and `scripts/lab_load_test.py` fire **100 requests at once** at each endpoint. Each request waits 1 second. Measured on this Mac (11 cores) with one Uvicorn process:

| Endpoint | Code | Predicted | **Measured** | `/health` during the burst | Why |
| --- | --- | --- | --- | --- | --- |
| `/lab/sync-sleep` | `def` + `time.sleep(1)` | ~3 s | **3.09 s** | 0.00 s | 40 threads: 3 rounds (40 + 40 + 20) |
| `/lab/async-sleep` | `async def` + `await asyncio.sleep(1)` | ~1 s | **1.17 s** | 0.00 s | All 100 wait together on one thread |
| `/lab/async-blocking` | `async def` + `time.sleep(1)` | ~100 s | **100.68 s** | **100.58 s** | The bug: the loop is frozen; requests run one by one, and `/health` hangs too |
| `/lab/async-to-thread` | `await asyncio.to_thread(time.sleep, 1)` | ~7 s | **7.07 s** | 0.00 s | Safe again, but back to a thread pool: asyncio's default pool has `min(32, cores + 4)` = 15 threads here, so 7 rounds. FastAPI's own `run_in_threadpool` would use its 40 |
| `/lab/db-sleep` | `SELECT pg_sleep(1)`, pool 10 + 10 | ~5 s | **5.15 s** | **5.02 s** | 20 connections: 5 rounds. Not predicted: `/health` needs a connection too, so it queued behind the slow queries |

Within one request, `/lab/sequential` (5 waits of 0.2 s in a row) takes ~1 s and `/lab/concurrent` (the same 5 in a `TaskGroup`) takes ~0.2 s.

`tests/test_lab.py` re-checks the main claims on every test run.

---

## Async SQLAlchemy Rules (Phase 1)

| Rule | Why | Where |
| --- | --- | --- |
| `await` the call that talks to the database: `(await db.scalars(stmt)).all()` | `.all()` only reads rows that already arrived. `await db.scalars(stmt).all()` calls `.all()` on the coroutine object and fails | `event_repository.py` |
| `expire_on_commit=False` | After commit, reading an expired attribute would need a hidden SELECT, which is impossible without `await` (`MissingGreenlet`) | `database.py` |
| `lazy="raise"` on every relationship + `joinedload` / `selectinload` in the query | Lazy loading is a hidden SELECT, the same problem. `raise` gives a clear error instead of `MissingGreenlet` | `models/event.py`, test in `test_errors_and_async_rules.py` |
| `joinedload` for many-to-one, `selectinload` for collections | A JOIN to a collection repeats the parent row per child; `selectinload` sends one `IN (...)` query instead | `event_repository.py` |
| Never two queries at once on one session | One session = one connection = one query at a time. Parallel work needs separate sessions | `database.py` |
| Sync code that needs a connection → `await connection.run_sync(fn)` | `metadata.create_all` and Alembic migrations are sync code; `run_sync` bridges them (greenlet) | `alembic/env.py`, `tests/conftest.py` |
| `add()` is not awaited, `commit()` / `flush()` / `execute()` are | `add` only remembers the object; the others talk to PostgreSQL | `scripts/seed_demo_data.py` |

## In an Async App, the Connection Pool Is the Limit (Phase 1)

- **SpendWise rule:** `pool_size + max_overflow >= 40 threads`, or it could deadlock.
- **Async:** there's no thread pool for endpoints, so that deadlock can't happen. The pool simply caps how many requests can use the database at once. The others wait cheaply.
- **The lab showed the catch:** the pool is shared by every endpoint. 100 slow queries made `/health` wait 5 s.
  - Keep queries short.
  - Never hold a connection while waiting on something else (an outside service).
- **When a request waits longer than `pool_timeout`,** SQLAlchemy raises `TimeoutError`. We answer **503 `SERVER_BUSY` + `Retry-After: 2`** instead of 500: "busy, try again", not "bug". `tests/test_errors_and_async_rules.py` causes a real pool timeout to prove it.
- **Size the pool by what PostgreSQL can take** (`max_connections` = 100 by default, shared by every process), not by threads.

## Plain `def` Inside an Async App (Phase 1)

FastAPI decides per function:
- `async def` endpoint/dependency → called on the event loop.
- `def` endpoint/dependency → sent to the 40-thread pool, so it can't freeze the loop.

So in an async app:
- Dependencies that never block should be `async def` too (`get_event_service`), to skip the thread hop.
- Helpers that only work on loaded data (`price_type_of`, `to_event_summary`) stay plain `def`. They're called directly from async code and don't wait for anything. (Kotlin: only functions that call suspend functions need `suspend`.)

## Async Tests (Phase 1)

| SpendWise | Evently |
| --- | --- |
| `TestClient(app)` | `AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")` |
| `def test_x(client)` | `async def test_x(client)` (pytest-asyncio, `asyncio_mode = auto`) |
| `client.get(...)` | `await client.get(...)` |
| One request at a time | `await asyncio.gather(client.get(...), client.get(...))`: real concurrency inside a test |

Gotchas met:
- **One event loop for the whole run** (`asyncio_default_*_loop_scope = session` in `pytest.ini`). A connection belongs to the loop that opened it.
- **`ASGITransport` doesn't run the lifespan.**
- **`raise_app_exceptions=False`** makes a crash come back as the 500 response a real client would see.

## Measuring: Check Your Tool First (Phase 1)

- **What happened:** the lab's first runs said `async-sleep` took 2.1 s. When the load-test client was **reused** between bursts, ~70 of 100 requests waited an extra second. A fresh client per burst gave 1.0 s for all 100.
- **Where the problem was:** the client's kept-alive connections, not the server.
- **Rule:** before trusting a load test, check that the load generator isn't the bottleneck. Run it twice, change one thing, compare.


---

## CPU Work in an Async Server (Phase 2)

Waiting (network, database) and computing (hashing, image resizing, big JSON) are different problems:

| | Waiting (I/O) | Computing (CPU) |
| --- | --- | --- |
| Example | `await db.execute(...)`, `await httpx.get(...)` | Argon2: ~25–40 ms of pure CPU per password |
| Can it `await`? | Yes: the coroutine suspends | No: there's nothing to wait for, just work |
| On the event loop | Fine | ❌ Every other request stops (`/lab/hash-blocking`: `/health` took 2.2 s) |
| Fix | Use the async library | `await asyncio.to_thread(fn)` **and** a limit (`Semaphore`) |

**Does a thread help, given the GIL?**
- Only if the work releases the GIL. C extensions like argon2 usually do while they compute.
- Measured: with 4 threads hashing, the main thread kept 73% of its Python speed (50% next to a pure-Python thread).
- Pure-Python CPU work does *not* release the GIL, so it needs separate *processes* (`ProcessPoolExecutor`, a worker service), not threads.

**Why a limit?**
- `to_thread` uses asyncio's 15-thread pool. 15 Argon2 hashes × 4 lanes each ≈ 60 busy threads on 11 cores.
- The loop wasn't blocked, but it was starved of CPU: `/health` took 0.01–1.26 s.
- `asyncio.Semaphore(2)` lets only 2 hashes run at once; the other logins wait as suspended coroutines. `/health` went to 0.00 s, and the total time stayed the same.

```python
_hashing_slots = asyncio.Semaphore(2)

async def hash_password(password: str) -> str:
    async with _hashing_slots:                       # Kotlin: semaphore.withPermit { }
        return await asyncio.to_thread(password_hasher.hash, password)
```

## Roles and Permissions (Phase 2)

- **Authentication** (who are you?) → 401. **Authorization** (may you do this?) → 403.
- Check permissions **on the server** in a dependency (`require_role(UserRole.ADMIN)`). The app hiding a button is UX, not security.
- **The role comes from the database row** loaded on every request, not from a claim in the JWT. A demotion or a disabled account takes effect immediately.
- **Mass assignment:** never let request fields choose privileges. `extra="forbid"` turns `{"role": "ADMIN"}` into a 422; the service sets `role=ATTENDEE` itself.
- **Bootstrapping:** the first admin can't come from an endpoint (who would protect it?). It comes from a script run on the server (`scripts/create_admin.py`), like Django's `createsuperuser`.
- **"Me" endpoints** (`/organizer/profile`, no id in the URL) can't be pointed at someone else's data.

## Testing Races With asyncio.gather (Phase 2)

`TestClient` (SpendWise) sends one request at a time. `AsyncClient` can send two **at the same moment**:

```python
responses = await asyncio.gather(refresh(client, token), refresh(client, token))
assert sorted(r.status_code for r in responses) == [200, 401]   # never [200, 200]
```

Each request gets its own session and connection (as in production), so the `FOR UPDATE` row lock really is tested. The same trick proves the UNIQUE email constraint: two simultaneous registrations give one 201 and one 409. Phase 5 uses it for overselling.

## Server-Generated Values After INSERT (Phase 2)

`created_at` comes from PostgreSQL (`server_default=now()`), not Python. In sync SpendWise, reading it after commit could quietly run a SELECT. In async that would be `MissingGreenlet`.

`/auth/register` returns `createdAt` straight after the commit without problems. SQLAlchemy 2 fetches server-generated values of an INSERT in the same statement (`INSERT ... RETURNING`). Values changed by an UPDATE on the server (`updated_at` with `onupdate=func.now()`) are not fetched. Reading those afterwards needs `await db.refresh(obj)`.

## Flaky Tests From Equal Sort Keys (Phase 2)

- **What happened:** a test expected two events in creation order. They started in the same second, and the API orders same-second events by `id`, a random UUID. So the test passed about 3 times in 4.
- **Rule:** when a test asserts an order, give every row a distinct sort key, or sort the expectation the same way the API does.

## Shell Gotchas (Phase 2)

- **zsh doesn't split variables into words.** `c="upgrade head"; alembic $c` passes ONE argument ("upgrade head") in zsh; bash would pass two. Use separate commands, an array (`args=(upgrade head); alembic $args`), or `${=c}`.

---

## State Machines and Action Endpoints (Phase 3)

```text
DRAFT ──publish──> PUBLISHED ──cancel──> CANCELLED
  └──delete──> (gone)
```

- **One source of truth:** a table of which states each action may start from (`ALLOWED_FROM` in `organizer_event_service.py`). Every action checks it first: wrong state → 409.
- **Actions get their own endpoints** (`POST /organizer/events/{id}/publish`), not `PATCH {"status": "PUBLISHED"}`. A transition does more than set a field: a checklist, a timestamp, later notifications. A generic status PATCH could also jump DRAFT → CANCELLED.
- **The database guards the facts:** `CHECK (status <> 'PUBLISHED' OR published_at IS NOT NULL)`. It caught our own test fixture on day one.
- **Kotlin comparison:** a `sealed interface` state plus a reducer that refuses impossible transitions. Here the refusal is a 409 the client must handle.

## Two Layers of Validation (Phase 3)

| Layer | Checks | Error |
| --- | --- | --- |
| Pydantic schema | One request's shape: types, lengths, `endsAt > startsAt` when **both** are in the body | 422 `VALIDATION_ERROR` |
| Service | Anything needing the stored data: the merged PATCH result, the current state, children (sessions inside the event), sold counts | 409 `CONFLICT` / 422 `BUSINESS_RULE` |

- **PATCH trap:** `{"endsAt": "..."}` alone passes the schema. Only the merged event shows it's now before `startsAt`.
- **Checklists:** return every problem at once (`errors: [...]`), so the user fixes everything in one go.

## Check-Then-Act Races and Row Locks (Phase 3)

Publish checks "is it a DRAFT?", and so does delete. Without a lock, both can pass the check at the same moment, and a published event gets deleted.

```python
select(Event).where(...).with_for_update(of=Event).execution_options(populate_existing=True)
```

- `FOR UPDATE`: the second request's SELECT **waits** until the first commits, then reads the new state.
- `of=Event`: lock only the event row. PostgreSQL refuses `FOR UPDATE` on the nullable side of an outer join.
- `populate_existing`: replace any copy already in the session with the freshly locked row.
- **Alternatives:**
  - an atomic conditional UPDATE (`UPDATE ... WHERE status = 'DRAFT'`, then check the row count; Phase 5 uses this for seats);
  - optimistic locking (a version column, 409 on mismatch).

## Testing Races: Make Sure the Test Can Fail (Phase 3)

`asyncio.gather` on two in-process requests does **not** guarantee they overlap. The first usually finishes before the second reads anything.

- Experiment: we removed the lock, and both race tests (publish vs delete, Phase 2's double refresh) still passed every run.
- Fix: widen the window inside the test, with a `monkeypatch` that pauses 0.2 s right after the locked read:

```python
async def slow_get_owned(self, organizer_id, event_id, lock=False):
    event = await original_get_owned(self, organizer_id, event_id, lock=lock)
    if lock:
        await asyncio.sleep(0.2)      # the other request runs meanwhile
    return event
```

Now: with the lock, pass; without it, fail every time (`(200, 204)` and `[200, 200]`).

**Rule: a concurrency test isn't done until you've watched it fail with the protection removed.**

## N+1 Queries (Phase 3)

- **The pattern:** listing N events, then loading each one's ticket types and sessions separately = 1 + 2N queries.
- `selectinload` = 3 queries whatever N is: one `WHERE event_id IN (...)` per relationship.
- **In sync code** lazy loading hides N+1 (it works, just slowly). **In async code** with `lazy="raise"` it's an error instead.
- **Prove it with a test:** count statements with an event listener on `engine.sync_engine` (`before_cursor_execute`) for N=1 and N=6. Here: exactly 5 both times.

## Async SQLAlchemy Gotchas Met in Phase 3

| Gotcha | What happened | Fix |
| --- | --- | --- |
| Server-set value after UPDATE | `updated_at` (`onupdate=now()`) was expired after commit; reading it → `MissingGreenlet`, 500 | `__mapper_args__ = {"eager_defaults": True}`: `UPDATE ... RETURNING updated_at` |
| `session.delete()` is a coroutine | `add()` is plain, but `delete()` may load children for cascades | `await db.delete(obj)`; forgetting `await` silently deletes nothing |
| Collections on a new object | After flush, an untouched relationship counts as "not loaded" and `lazy="raise"` refuses it | Create with `ticket_types=[]`, `sessions=[]` |
| Child removal | `event.ticket_types.remove(tt)` + `cascade="all, delete-orphan"` | SQLAlchemy sends the DELETE at commit |

## Alembic Doesn't Detect CHECK Constraints (Phase 3)

- **What happened:** autogenerate saw the two new columns but not the two new `CheckConstraint`s, and `alembic check` reported "no changes".
- **Rule:** after adding a CHECK in a model, write `op.create_check_constraint(op.f("ck_..."), ...)` by hand. `op.f()` stops the naming convention from adding the prefix twice.

---

## Full-Text Search in PostgreSQL (Phase 4)

```sql
SELECT to_tsvector('english', 'Learning Habits Workshop');
-- 'habit':2 'learn':1 'workshop':3        lower-case, STEMMED, positions; stop words dropped

SELECT websearch_to_tsquery('english', 'workshops -music');
-- 'workshop' & !'music'

WHERE search_vector @@ websearch_to_tsquery('english', :q)   -- "matches"
```

| | `LIKE '%term%'` | Full-text search |
| --- | --- | --- |
| Matches | Letter sequences ("art" matches "smart") | Words, stemmed ("workshops" = "workshop") |
| Index | A B-tree can't help a leading `%` | GIN index on the tsvector |
| Syntax for users | None | `"phrase"`, `-exclude`, `or` via `websearch_to_tsquery` |
| Ranking | No | `ts_rank` with weights A–D |
| Typos | No | No (add `pg_trgm`) |

How we built it:
- **A STORED generated column** (`Computed(..., persisted=True)`): PostgreSQL recomputes it on every write. It's never written from Python and never read (`deferred_raiseload`).
- **A GIN index:** an inverted index, word → rows, like the index at the back of a book.
- **One document per event.** It includes the organizer's name, so every word of a query is judged against the whole event. Matching each source separately broke `-exclude` and multi-word queries.

## Denormalization (Phase 4)

A generated column can only read its own row, so `events.organizer_name` copies the organizer's name: the same fact stored twice, on purpose.

**Rules:**
- Every write path is explicit: creating an event copies the name, and a rename updates all of that organizer's events in the same transaction.
- `NOT NULL`, so code that forgets fails loudly.
- A test proves a rename is searchable.

**Alternatives:** a database trigger (automatic, but hidden), or a search engine fed by events.

## Cursor (Keyset) Pagination (Phase 4)

```sql
-- OFFSET: skip N, then take 20. Shifts when rows are added; reads and discards N rows.
ORDER BY starts_at, id LIMIT 20 OFFSET 40000
-- CURSOR: take 20 AFTER a position. Stable, and starts right at the position in the index.
WHERE (starts_at, id) > ('2026-11-28T18:00:00Z', '4887c71d-...') ORDER BY starts_at, id LIMIT 21
```

- The sort key must be **unique**, hence `id` as a tie-breaker. An index on exactly `(starts_at, id)`.
- **LIMIT n + 1:** the extra row says whether there's a next page, with no `COUNT(*)`.
- **Opaque cursors** (base64 JSON): clients send them back and never build them. A broken one → 422.
- **Measured at row 40,000:** OFFSET 5–18 ms, cursor 0.02–0.035 ms.
- **Kotlin comparison:** Paging 3's `nextKey`.

## Per-User State on Shared Content (Phase 4)

**Link tables** `saved_events (user_id, event_id)`:
- a composite primary key, so each pair can exist only once;
- `ON CONFLICT DO NOTHING` makes saving **idempotent**, so `PUT` can be retried safely.

**Flags on a page:**
- one `SELECT event_id FROM saved_events WHERE user_id = ? AND event_id IN (...)`;
- then a set lookup per event in Python;
- a test proves the query count is the same for 1 or 8 events.

**Optional auth:**
- no token → anonymous;
- a bad token → 401. The app believes it's logged in, so the error must be visible.

**Caching:** a response that depends on who asks needs `Cache-Control: private` or `Vary: Authorization` before any CDN may cache it.

## gather vs TaskGroup When Something Fails (Phase 4)

```python
await asyncio.gather(a(), b())        # b fails -> the error is raised, BUT a() KEEPS RUNNING
async with asyncio.TaskGroup() as g:  # b fails -> a() is CANCELLED and awaited, then ExceptionGroup
    g.create_task(a()); g.create_task(b())
```

Met for real: a test sent two queries on one `AsyncSession`. SQLAlchemy refused the second, but with `gather` the first was still running when the session closed (`IllegalStateChangeError`).
- **Prefer `TaskGroup`:** structured concurrency, like Kotlin's `coroutineScope`.
- **Catch its errors** with `except* SomeError` or `pytest.raises(ExceptionGroup)` + `group_contains`.

## Measuring Indexes (Phase 4)

- **Small tables lie:** with 10 rows PostgreSQL reads the table directly, and that's faster. Test indexes on realistic amounts of data.
- **`scripts/explain_search.py`:** inserts 50,000+ rows in a transaction, `ANALYZE`, `EXPLAIN (ANALYZE, BUFFERS)`, `ROLLBACK`. Real plans, no leftover data.
- **To see what the index is worth,** compare with `SET LOCAL enable_indexscan = off` (and `enable_bitmapscan`).

---

## Overselling, Lost Updates and Atomic Updates (Phase 5)

Three ways to take a seat, measured with 20 people racing for 5 seats (`tests/test_booking_strategies.py`):

```python
# 1. NAIVE: read, decide in Python, write back. ❌
ticket_type = await session.get(TicketType, id)           # everyone reads sold = 0
if ticket_type.sold < ticket_type.capacity:
    ticket_type.sold = ticket_type.sold + 1                # everyone writes sold = 1
# -> 20 people "got a seat", sold = 1: oversold AND a lost update

# 2. PESSIMISTIC LOCK: the same, after SELECT ... FOR UPDATE. ✅ (others wait for the lock)
# 3. ATOMIC CONDITIONAL UPDATE: check and take in ONE statement. ✅ (what the app uses)
UPDATE ticket_types SET sold = sold + 1 WHERE id = :id AND sold < capacity RETURNING id
```

Why the last one is correct:
- PostgreSQL updates a row one transaction at a time.
- Each waiting UPDATE re-checks `sold < capacity` against the row **as it is now**.
- There's no gap between seeing a free seat and taking it.

**CHECK constraints don't catch lost updates:** the counter never exceeded capacity; it was just wrong. Rule: **compute in SQL** (`sold = sold + 1`), never in Python (`sold = 10`).

Kotlin comparison: `AtomicInteger.compareAndSet` versus `x = x + 1` from two threads.

## Partial Unique Indexes as Business Rules (Phase 5)

```sql
CREATE UNIQUE INDEX uq_tickets_one_active_per_user_event
    ON tickets (user_id, event_id) WHERE status <> 'CANCELLED';
```

- **"One active ticket per event"**, but you may book again after cancelling. A plain UNIQUE would forbid that.
- **The service checks first, for a friendly 409.** The index is the real guard: two taps at once both pass the check, and the second INSERT fails.
- **On `IntegrityError`, roll back the whole transaction,** including the seat that request already took. Proven: `sold` ended at 1, not 2.

## Idempotency Keys (Phase 5)

Mobile networks drop responses. The app sent "book", the server booked, and the answer never arrived. Should the app retry?

1. The app makes a UUID per booking **attempt** and sends it as `Idempotency-Key`, the **same** one on every retry.
2. The server's **first** statement is `INSERT INTO idempotency_keys ... ON CONFLICT DO NOTHING RETURNING key`:
   - inserted → do the work, store the response **in the same transaction**, commit;
   - conflict → `SELECT` the stored response and return it (`Idempotent-Replayed: true`).
3. **Two retries at the same moment:** the second INSERT **waits** for the first transaction. If it committed, the second replays; if it rolled back, the second does the work.
4. **Only successes are stored.** A failure (SOLD_OUT) rolls the key back too, so a retry really tries again. It had no side effects, so that's safe.
5. **The same key with a different body → 422.** That's a client bug, not a retry.

Keys are per user (`PRIMARY KEY (user_id, key)`). Delete old ones after a day or so.

## Idempotent Actions Without Keys (Phase 5)

Some actions are naturally safe to repeat, if you design them so:
- **Cancel a ticket:** lock the row. If it's already CANCELLED, return it unchanged. Never release the seat twice.
- **Check in:** a second scan → 200 + `alreadyCheckedIn: true`, keeping the first scan's time.
- **PUT / DELETE saved events (Phase 4):** `ON CONFLICT DO NOTHING` and deleting 0 rows.

## Load Testing Honestly (Phase 5)

1. **Check the client first.**
   - One Python httpx process topped out at ~80–380 requests/s. ApacheBench (C) got 2,375/s from `/health`.
   - Use `ab` / `wrk`, or spread a Python client over several **processes**.
   - If adding client processes stops helping, the server is the limit.
2. **Measure CPU seconds, not snapshots.** Read `ps -o time=` before and after and divide by the run's length. Here: 9.8 CPU-s in 11.1 s ≈ one core busy. One Python process = one core, so scale with worker processes.
3. **Know the OS limits.** macOS `kern.ipc.somaxconn = 128`: 1,000 new connections at once → "connection refused". Linux servers usually allow 4,096. Load balancers reuse connections.
4. **Verify correctness, not just speed.** After every run, compare the database's `sold` with `COUNT(tickets)`.

---

## The Transactional Outbox (Phase 6)

**The problem:** "Book the seat AND send a push." Two systems, and no transaction covers both:

| Approach | What goes wrong |
| --- | --- |
| Send, then commit | The commit fails: a push for a booking that doesn't exist |
| Commit, then send | The process dies in between: a booking with no push, ever |
| Send inside the transaction | The request waits on someone else's server while holding a DB connection and the seat's row lock |

**The outbox:**
- INSERT a `notifications` row in the **same transaction** as the booking. Both exist, or neither.
- A **worker** sends pending rows later and marks them done.
- The request never touches the network.

The row stores **what happened** (kind + ids), not the text. The worker re-checks it at send time: a reminder for a cancelled ticket is SKIPPED.

## At-Least-Once Delivery (Phase 6)

**The trap:** the worker crashes after the provider accepted a push but before recording SENT. It will send it again. Exactly-once delivery over a network isn't possible.

**The fix:**
- **at-least-once** delivery (retries);
- an **idempotent receiver**: every push carries `Idempotency-Key: <notification id>`, and the provider drops repeats.

It's the same idea as Phase 5's booking keys, with us as the client this time.

## A Job Queue in PostgreSQL: SKIP LOCKED + Leases (Phase 6)

```sql
UPDATE notifications SET status = 'SENDING', locked_until = now() + interval '60 seconds', attempts = attempts + 1
WHERE id IN (SELECT id FROM notifications
             WHERE (status = 'PENDING' AND due_at <= now())
                OR (status = 'SENDING' AND locked_until < now())
             ORDER BY due_at LIMIT 50
             FOR UPDATE SKIP LOCKED)
RETURNING id;
```

- **SKIP LOCKED:** concurrent workers get different rows. Measured without it: 100 sends for 60 messages.
- **Commit the claim at once,** then do the slow work with **no** transaction open.
- **The lease:** if a worker dies, its rows come back when `locked_until` passes.
- **Record results only `WHERE status = 'SENDING'`,** so a late worker can't overwrite a row someone else took over.

Alternatives for bigger systems: Redis queues, RabbitMQ, SQS, Kafka. A PostgreSQL queue is simple and transactional with your data, and good for thousands of jobs a second.

## Fan-Out with TaskGroup + Semaphore + timeout (Phase 6)

```python
slots = asyncio.Semaphore(20)                      # at most 20 in flight

async def send_one(push):
    async with slots:
        try:
            async with asyncio.timeout(5):         # a deadline for the whole call
                await client.send(push)
            return push, None
        except (PushError, TimeoutError) as error:
            return push, str(error)                # an error is a VALUE, not an exception

async with asyncio.TaskGroup() as group:
    tasks = [group.create_task(send_one(p)) for p in pushes]
```

- **Measured:** 100 × 0.1 s took 10.36 s one by one and 0.58 s with 20 in flight (0.16 s with 100). One thread, no extra DB connections.
- **Why catch inside each task?** In a `TaskGroup`, a task that **raises** cancels all the others: right for all-or-nothing work, wrong when 199 pushes shouldn't die with one.
- **Why a limit?** To be polite to the provider, stay within the HTTP client's connection pool, and keep memory bounded.
- **This is the shape of AI workloads too:** summarise 500 documents with an LLM API = fan-out with a limit (the API's rate limit), timeouts and retries.

Kotlin comparison: `coroutineScope { items.map { async { semaphore.withPermit { withTimeout(5_000) { send(it) } } } }.awaitAll() }`.

## Retries: Exponential Backoff + Jitter (Phase 6)

```python
delay = base * 2 ** (attempt - 1) + random.uniform(0, base)    # 2 s, 4 s, 8 s, 16 s ... + noise
```

- **Exponential:** a provider that's down gets fewer and fewer requests.
- **Jitter:** 1,000 messages that failed together don't all retry in the same second (no "thundering herd").
- **A maximum** (5 attempts) → `FAILED`, kept for a human to look at.
- **Measured with 30% failures:** 100/100 delivered, 143 requests.

## Background Work and Graceful Shutdown (Phase 6)

| | asyncio task in the API (lifespan) | Separate process (`scripts/run_worker.py`) |
| --- | --- | --- |
| Setup | One process | One more process to run |
| Scaling | With the API | Independently (several workers are fine: SKIP LOCKED) |
| Risk | Shares the API's event loop and CPU | Isolated |

Graceful shutdown, in order:
1. **`stop.set()`:** don't start another batch.
2. **Wait** (with a grace period) for the current batch to be **sent and recorded**.
3. **Only then** `cancel()`.

What cancelling first does, shown by a test: the batch stays `SENDING` until the lease expires, then gets sent again.

Signals in asyncio:
- `loop.add_signal_handler(SIGTERM, stop.set)`. The handler only sets the event; the worker notices it between batches.
- SIGTERM is what Docker and Kubernetes send on stop.

Keep a reference to every `asyncio.create_task(...)`: asyncio holds tasks only weakly.

## Fakes for External Services (Phase 6)

A tiny FastAPI app stands in for the push provider (`app/fakes/push_provider.py`):
- configurable latency and failure rate;
- idempotency;
- counters: requests, duplicates, peak requests in flight.

**Tests** reach it in memory (`httpx.ASGITransport`). **Demos** run it on a port. Better than mocks: the real HTTP client code runs, and the fake behaves like a slow, flaky remote service. The counters made the duplicates measurable.

---

## Real-Time: Polling vs SSE vs WebSockets (Phase 7)

| | Polling | Server-Sent Events | WebSockets |
| --- | --- | --- | --- |
| Direction | Client asks | Server → client | Both ways |
| Protocol | Normal requests | One long HTTP response (`text/event-stream`) | Upgraded connection |
| Reconnect | — | Built in (`retry:`) | Write it yourself |
| Cost | 1 request per viewer per interval, mostly "nothing changed" | An open connection, idle until something changes | An open connection |
| Good for | Rare changes | Live counters, feeds, notifications, **streaming LLM tokens** | Chat, games, collaboration |
| Android | Retrofit + a timer | `okhttp-sse` EventSource | OkHttp WebSocket |

The SSE format is plain text, one blank line after each message:

```text
retry: 3000

event: seats
data: {"seatsLeft": 44}

: keep-alive
```

## Serving Thousands of Streams From One Process (Phase 7)

- **A stream is an async generator** suspended at `await queue.get()`: no thread, a few KB.
- **Never hold a DB connection in a stream.** The pool has 20; viewers can be thousands.
  - The endpoint takes a session **factory** and opens short sessions.
  - Measured: 1,000 streams, 11 connections.
- **Load once, fan out the data.** One `LISTEN` connection per process, one snapshot query per change, `put_nowait` into every viewer's size-1 queue (newest wins).
- **Coalescing:** notifications that arrive during a load become one more load. Measured: 200 → 18 queries.
- **Keep-alive comments** keep proxies from closing idle streams and reveal disconnected clients.
- **Shutdown:** streams never end by themselves. Measured: with an open stream, Uvicorn ignored SIGTERM for 25+ s. Use `--timeout-graceful-shutdown`; the client reconnects.

## PostgreSQL LISTEN/NOTIFY (Phase 7)

```sql
SELECT pg_notify('seats_changed', '<event id>');   -- inside the booking transaction
LISTEN seats_changed;                               -- on a dedicated connection (asyncpg add_listener)
```

- **Transactional:** delivered at COMMIT, dropped on ROLLBACK. A sold-out booking announces nothing (tested).
- **Broadcast:** every listening connection gets it, so every API process.
- **Not stored:** a listener that's disconnected misses it. Reconnect, then refresh.
- **Small payloads** (an id), not data: listeners load what they need.

## Rate Limiting (Phase 7)

```sql
INSERT INTO rate_limit_counters (key, window_start, count) VALUES ('login:email:ali@x.com', '10:15:00', 1)
ON CONFLICT (key, window_start) DO UPDATE SET count = rate_limit_counters.count + 1
RETURNING count;
```

- **Shared and atomic:** all processes, one counter; 20 simultaneous attempts against a limit of 10 → exactly 10 pass.
- **Count first, in its own committed transaction.** Measured without it: 6 wrong passwords → six 401s, never limited.
- **Per IP *and* per account:** IP limits slow bots; email limits protect one account from many IPs.
- **429 + `Retry-After`;** the app can wait exactly that long.
- **Fixed windows reset at the minute,** so up to 2× the limit can pass across a boundary. A test hit this; tests now freeze the limiter's clock.
- **UNLOGGED tables:** no write-ahead log, faster, emptied after a crash. Fine for counters.
- **Behind a proxy,** trust `X-Forwarded-For` only from the proxy (`--proxy-headers --forwarded-allow-ips`).

## Scaling Out and Hot Rows (Phase 7)

**More Uvicorn workers** = more CPU cores, but **each has its own connection pool and its own LISTEN connection**: count them against PostgreSQL's `max_connections` (100).

**Measured:**
- 1 event: 1 worker 187/s, 4 workers 183/s;
- 20 events: 235/s → 334/s.

All bookings of one ticket type lock one row until COMMIT: a **serialization point** no number of processes removes.

**Find what's waited on:**

```sql
SELECT wait_event_type, wait_event, count(*) FROM pg_stat_activity WHERE state = 'active' GROUP BY 1, 2;
```

`Lock:transactionid` = waiting for another transaction (a row lock). `LWLock:BufferContent` / `MultiXact…` = many sessions sharing locks on one row.

**Foreign keys take shared locks:** inserting a ticket share-locks its `ticket_types` row. That's why taking the seat *last* backfired with 4 workers.

**Real fixes for one very hot row:**
- split the counter into N rows;
- queue the work;
- an in-memory counter (Redis) with reconciliation.

## SQLAlchemy Defaults Apply at INSERT (Phase 7)

`mapped_column(default=True)` fills the value when the row is **inserted**, not when the Python object is created. `User(...)` that's never saved has `notifications_enabled = None`. Set the value yourself when building objects you don't save (tests, previews).

## Testing With Time (Phase 7)

Code that depends on "now" (windows, expiry) needs a clock you can freeze. `utc_now()` as a function plus `monkeypatch` in tests: no more minute-boundary flakiness. (SpendWise Phase 6 injected a `Clock` for the same reason.)

## The Client Side of the Contract (Phase 8A)

Every server feature of Phases 1 to 7 needs matching code in the app. The pairs, as built in the Evently Android app:

| Server (phase) | Client |
| --- | --- |
| Refresh tokens rotate; reusing an old one revokes the login (2) | OkHttp `Authenticator` + `synchronized`: many parallel 401s → **one** refresh. Measured: 4 → 1 |
| `isSaved` / `isRsvped` per user on shared events (4) | Cache the flags on the event row; wipe the cache when the user changes |
| List items are summaries, the detail has more (1) | Never let a summary overwrite detail-only fields (`EventDao.upsertSummaries`) |
| 409 `SOLD_OUT` from an atomic seat claim (5) | Expect "no": show the server's message, reload the real numbers |
| Idempotency-Key replays the first answer (5) | Same key while retrying the same request, a new key when the request changes |
| 429 + `Retry-After` (7) | Read the header, say how long to wait |

## Kotlin's `async`/`await` Is `asyncio.gather` (Phase 8A)

```kotlin
val events = coroutineScope {
    val featured = async { api.getEvents(featured = true) }
    val upcoming = async { api.getEvents() }
    featured.await().items + upcoming.await().items
}
```

```python
featured, upcoming = await asyncio.gather(get_events(featured=True), get_events())
```

Both start at once, and the total time is the slower one, not the sum (measured in the app: 527 ms instead of about 1,040 ms).

`coroutineScope` behaves like Phase 4's `TaskGroup`: if one call fails, the other is cancelled and the error is raised. That is the "structured concurrency" both languages adopted.

## flatMapLatest Cancels Like a Disconnected Client (Phase 8A)

The search screen sends a request for every (debounced) query. `flatMapLatest` CANCELS the previous search's coroutine when a new query arrives, so a slow answer for "and" can never replace the results for "android". It's the phone-side version of Phase 7's SSE stream, which stops working when `is_disconnected()` says the phone left.

One trap: an exception that escapes inside `flatMapLatest` ends the whole `uiState` flow. Catch it inside, per query.

## Contract Tests (Phase 8A)

The app's unit tests decode **JSON recorded from this API** (`app/src/test/resources/api/`) with the app's own parser and mappers. If the API renames `seatsLeft`, a fast JVM test fails on the laptop, not a user's phone. It's the cheap half of "consumer-driven contracts" (tools like Pact do the full version: the server's CI also checks the client's expectations).

Enums are Strings in the DTOs, converted with a fallback. A NEWER server with a new category then degrades one field instead of failing the whole list. Keep that in mind when adding enum values here: old app versions are still installed on people's phones.

## The Other End of an SSE Stream (Phase 8B)

Phase 7 built the stream; the Android app consumes it. What the client has to get right:

| Concern | In the app | Why |
| --- | --- | --- |
| A callback API → a Flow | `callbackFlow { ... awaitClose { eventSource.cancel() } }` | Cancelling the collector closes the HTTP connection, and the server's `finally` unsubscribes the phone |
| Reconnecting | Its own loop with backoff (3 → 30 s) | OkHttp's EventSource ignores `retry:`; only browsers reconnect by themselves |
| Read timeout | 45 s, with the server's keep-alive every ~15 s | "No bytes for 45 s" means dead, not "the response is long" |
| Logging | HEADERS, never BODY | A BODY logger reads to the END of the response, and this one has none |
| Lifecycle | Part of `uiState` with `WhileSubscribed(5_000)` | Measured: 1 connection while visible, 0 ten seconds after Home |
| Where updates go | Into Room | Every screen observing the event updates; one write |

Measured on the emulator: 3 bookings from another account moved an open screen from 22 to 19 seats with no request from the app. The API was stopped and restarted under it: "retrying in 6 s", then live again.

## Exception Transparency (Phase 8B)

```kotlin
flow {
    try {
        source.open(id).collect { emit(it) }   // WRONG: also catches errors thrown by OUR collector
    } catch (e: IOException) { ... }
}
```

The `emit()` inside `collect` runs the downstream code (the ViewModel). A try/catch around it would swallow the downstream's exceptions, so Kotlin forbids it ("exception transparency"). Use `.catch { }`: it only sees errors from upstream.

```kotlin
source.open(id).catch { /* dropped: reconnect */ }.collect { emit(it) }
```

## Partial Updates and Explicit Nulls (Phase 8B)

`PATCH /settings` changes only the fields sent; `"preferredCity": null` means "clear it". The app's `Json` has `explicitNulls = true`, so a DTO with all-optional fields would send `"preferredCity": null` every time the user only flipped notifications. The app builds the body with ONLY the changed field: `{"reminderMinutesBefore": 30}`. (Pydantic's side: `model_dump(exclude_unset=True)` is what makes "not sent" different from "sent as null".)

## Time Zones Belong to the User, Not the Server (Phase 8B)

The worker formats "Mon 07 Dec, 18:00" in the USER's time zone (Phase 6). The demo user's zone was UTC, the phone's was Asia/Karachi, so the notification and the app disagreed by 5 hours about the same event. The app now sends the phone's zone after login and on profile refresh. The rule from both SpendWise and Evently: **any time the server turns into text, or any "day" it computes, needs the user's zone**. The phone is the one that knows it.
