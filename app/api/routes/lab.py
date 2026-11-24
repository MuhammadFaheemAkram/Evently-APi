"""
THE SYNC-VS-ASYNC LAB (Phase 1): endpoints that are slow ON PURPOSE.

Development only (LAB_ENABLED=true in .env). main.py doesn't even register
this router otherwise. Each endpoint "waits" in a different way, and
scripts/lab_load_test.py fires 100 requests at each one at the same time.
The theory is in docs/LEARNING_NOTES.md; this file produces the numbers.

    /lab/sync-sleep        def        + time.sleep            the SpendWise way: a thread waits
    /lab/async-sleep       async def  + await asyncio.sleep   the async way: the request steps aside
    /lab/async-blocking    async def  + time.sleep            THE BUG: the whole loop stops
    /lab/async-to-thread   async def  + await to_thread(...)  the fix when you MUST call blocking code
    /lab/db-sleep          async def  + SELECT pg_sleep(...)  waiting on PostgreSQL: the POOL is the limit
    /lab/hash-blocking     async def  + Argon2 on the loop    Phase 2: CPU work blocks like time.sleep
    /lab/hash-to-thread    async def  + await hash_password   Phase 2: the fix used by /auth
    /lab/sequential        N awaits one after another         N × seconds
    /lab/concurrent        N awaits inside a TaskGroup        ~1 × seconds

Every answer includes `thread`: the name of the thread that ran the code.
`def` endpoints say "AnyIO worker thread"; `async def` ones say "MainThread"
(the event loop). A picture of where your code runs.
"""

import asyncio
import threading
import time
from typing import Annotated

from fastapi import APIRouter, Query, Request
from sqlalchemy import text

from app.api.deps import DbSession
from app.core.security import hash_password, password_hasher

router = APIRouter(prefix="/lab", tags=["Lab (development only)"])

# How long each endpoint waits. Small limits: this is a demo, not a weapon.
Seconds = Annotated[float, Query(ge=0, le=5, description="How long to wait.")]
Calls = Annotated[int, Query(ge=1, le=50, description="How many waits.")]


def lab_answer(endpoint: str, seconds: float, started: float) -> dict:
    return {
        "endpoint": endpoint,
        "seconds": seconds,
        "thread": threading.current_thread().name,
        "tookMs": round((time.perf_counter() - started) * 1000, 1),
    }


@router.get("/sync-sleep")
def sync_sleep(seconds: Seconds = 1.0):
    """
    PLAIN `def`: FastAPI runs it in its thread pool (40 threads), exactly like
    every SpendWise endpoint. time.sleep blocks THIS thread only; 40 requests
    can wait at once, the 41st waits for a free thread.
    """
    started = time.perf_counter()
    time.sleep(seconds)
    return lab_answer("sync-sleep", seconds, started)


@router.get("/async-sleep")
async def async_sleep(seconds: Seconds = 1.0):
    """
    `async def` + `await asyncio.sleep`: the coroutine SUSPENDS. The loop's
    one thread serves other requests meanwhile, so 100 of these all wait
    together, on one thread.
    """
    started = time.perf_counter()
    await asyncio.sleep(seconds)
    return lab_answer("async-sleep", seconds, started)


@router.get("/async-blocking")
async def async_blocking(seconds: Seconds = 1.0):
    """
    ❌ THE CLASSIC ASYNC BUG: a blocking call inside `async def`.
    FastAPI trusts `async def` and runs it ON the event loop. time.sleep
    doesn't suspend; it HOLDS the loop's only thread. Nothing else runs: no
    other request, not even /health. Requests are served one at a time.
    The same happens with requests.get(), a sync database driver, or heavy
    CPU work. (Android: Thread.sleep() on the main thread -> ANR.)
    """
    started = time.perf_counter()
    time.sleep(seconds)  # noqa: the bug, on purpose
    return lab_answer("async-blocking", seconds, started)


@router.get("/async-to-thread")
async def async_to_thread(seconds: Seconds = 1.0):
    """
    The FIX when a blocking call can't be avoided (an SDK with no async
    version, CPU work like password hashing): run it in a thread and AWAIT
    the result. The loop stays free. The limit is the thread pool again:
    asyncio's default pool has min(32, CPU cores + 4) threads.
    (Kotlin: withContext(Dispatchers.IO) { blockingCall() }.)
    """
    started = time.perf_counter()
    await asyncio.to_thread(time.sleep, seconds)
    return lab_answer("async-to-thread", seconds, started)


@router.get("/db-sleep")
async def db_sleep(db: DbSession, seconds: Seconds = 1.0):
    """
    Waits INSIDE PostgreSQL (pg_sleep), holding one pooled connection the
    whole time. The loop is free, but connections are not: with a pool of
    20, only 20 of these run at once; the rest queue for a connection.
    In an async app, THIS is the real limit for database-heavy endpoints.
    """
    started = time.perf_counter()
    await db.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": seconds})
    return lab_answer("db-sleep", seconds, started)


@router.get("/hash-blocking")
async def hash_blocking():
    """
    PHASE 2 ❌: real CPU work on the loop. One Argon2 hash (~40 ms) called
    directly inside `async def`. Not a sleep this time, but the effect is
    the same as /lab/async-blocking: while it computes, nobody else runs.
    """
    started = time.perf_counter()
    password_hasher.hash("lab-password-123")
    return lab_answer("hash-blocking", 0, started)


@router.get("/hash-to-thread")
async def hash_to_thread():
    """
    PHASE 2 ✅: the same hash through app.core.security.hash_password, which
    runs it in a worker thread (what /auth/register really does). The loop
    stays free, and because argon2's C code releases the GIL, several hashes
    can even run on several CPU cores at once.
    """
    started = time.perf_counter()
    await hash_password("lab-password-123")
    return lab_answer("hash-to-thread", 0, started)


@router.get("/live-stats")
async def live_stats(request: Request):
    """
    PHASE 7: the live-seats hub's counters in THIS process: how many viewers
    are connected, how many NOTIFYs arrived, and how many snapshot queries
    they caused (coalescing keeps the last number small).
    """
    hub = getattr(request.app.state, "live_seats", None)
    if hub is None:
        return {"enabled": False}
    return {
        "enabled": True,
        "viewers": hub.viewer_count(),
        "notificationsReceived": hub.notifications_received,
        "snapshotLoads": hub.snapshot_loads,
    }


@router.get("/sequential")
async def sequential(calls: Calls = 5, seconds: Seconds = 0.2):
    """
    N slow calls ONE AFTER ANOTHER (like calling 5 outside services in a
    row). Async doesn't make this fast by itself: 5 × 0.2 s = 1 s.
    """
    started = time.perf_counter()
    for _ in range(calls):
        await asyncio.sleep(seconds)  # pretend: one call to an outside service
    return lab_answer("sequential", seconds, started) | {"calls": calls}


@router.get("/concurrent")
async def concurrent(calls: Calls = 5, seconds: Seconds = 0.2):
    """
    The same N calls AT THE SAME TIME, with a TaskGroup (Python 3.11+):
    ~0.2 s total, on one thread. This is "fan-out": Phase 6 uses it to
    notify many phones, and AI apps use it to call several models or tools
    at once. (Kotlin: coroutineScope { repeat(n) { launch { ... } } }.)

    Leaving the `async with` waits for every task. If one fails, the
    others are cancelled and the error is raised here (structured concurrency).
    """
    started = time.perf_counter()
    async with asyncio.TaskGroup() as group:
        for _ in range(calls):
            group.create_task(asyncio.sleep(seconds))
    return lab_answer("concurrent", seconds, started) | {"calls": calls}
