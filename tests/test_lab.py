"""
The sync-vs-async lab as TESTS: small versions of scripts/lab_load_test.py
that prove the core claims on every test run.

asyncio.gather(...) fires several requests AT THE SAME TIME into the app (no
network: ASGITransport), then we measure how long all of them took together.
The waits are short (0.2 s) to keep the suite fast; the margins are wide so
a slow machine doesn't make them flaky.
"""

import asyncio
import time

WAIT = 0.2


async def fire(client, path: str, count: int) -> float:
    """Send `count` identical requests at once; return the total time in seconds."""
    started = time.perf_counter()
    requests = []
    for _ in range(count):
        requests.append(client.get(path, params={"seconds": WAIT}))
    responses = await asyncio.gather(*requests)
    for response in responses:
        assert response.status_code == 200, response.text
    return time.perf_counter() - started


async def test_where_the_code_runs(client):
    """`def` runs in a worker thread; `async def` runs on the event loop's thread."""
    sync_answer = (await client.get("/lab/sync-sleep", params={"seconds": 0})).json()
    async_answer = (await client.get("/lab/async-sleep", params={"seconds": 0})).json()

    assert sync_answer["thread"] == "AnyIO worker thread"
    assert async_answer["thread"] == "MainThread"


async def test_async_sleep_waits_together(client):
    """10 × 0.2 s, all suspended at once on ONE thread: ~0.2 s in total."""
    took = await fire(client, "/lab/async-sleep", 10)

    assert took < 5 * WAIT  # far below the 10 × 0.2 = 2 s of one-by-one


async def test_sync_sleep_waits_together_too_using_threads(client):
    """10 `def` requests fit in the 40-thread pool, so they also overlap."""
    took = await fire(client, "/lab/sync-sleep", 10)

    assert took < 5 * WAIT


async def test_blocking_inside_async_def_serializes_everything(client):
    """
    THE BUG: time.sleep inside `async def` holds the loop. 5 requests run
    strictly one after another: at least 5 × 0.2 = 1 s.
    """
    took = await fire(client, "/lab/async-blocking", 5)

    assert took >= 5 * WAIT * 0.95


async def test_to_thread_fixes_the_blocking_call(client):
    took = await fire(client, "/lab/async-to-thread", 5)

    assert took < 3 * WAIT


async def test_fan_out_concurrent_vs_sequential(client):
    """Inside ONE request: 5 waits one by one = ~1 s; with a TaskGroup = ~0.2 s."""
    sequential = (await client.get("/lab/sequential", params={"calls": 5, "seconds": WAIT})).json()
    concurrent = (await client.get("/lab/concurrent", params={"calls": 5, "seconds": WAIT})).json()

    assert sequential["tookMs"] >= 5 * WAIT * 1000 * 0.95
    assert concurrent["tookMs"] < 2 * WAIT * 1000


async def test_password_hashing_on_the_loop_blocks_and_in_a_thread_does_not(client):
    """
    Phase 2: real CPU work. While 5 hashes run ON the loop (hash-blocking),
    a /lab/async-sleep request sent at the same time can't even start until
    they're done. With hash-to-thread it finishes in about its own 0.2 s.
    """

    async def heartbeat_during(path: str) -> float:
        hashes = []
        for _ in range(5):
            hashes.append(client.get(path))
        started = time.perf_counter()
        sleeper = client.get("/lab/async-sleep", params={"seconds": WAIT})
        await asyncio.gather(*hashes, sleeper)
        return time.perf_counter() - started

    blocked = await heartbeat_during("/lab/hash-blocking")
    free = await heartbeat_during("/lab/hash-to-thread")

    assert blocked > free
