"""
THE LAB LOAD TEST: fire many requests AT ONCE at each /lab endpoint of a
RUNNING server and measure what happens. (Theory: docs/LEARNING_NOTES.md.)

1. Start the server in one terminal (LAB_ENABLED=true in .env):
       uvicorn app.main:app --port 8002
   (plain uvicorn: `fastapi dev` adds auto-reload, which we don't want while measuring)

2. In another terminal:
       python -m scripts.lab_load_test                    # every endpoint, 100 requests each
       python -m scripts.lab_load_test --requests 20      # quicker
       python -m scripts.lab_load_test --only async-sleep db-sleep
       python -m scripts.lab_load_test --only hash-blocking hash-to-thread   # Phase 2

For each endpoint it prints:
  - total:   how long ALL the requests took together
  - slowest: the slowest single request (time spent QUEUING + 1 s of waiting)
  - health:  how long a GET /health took when sent in the MIDDLE of the burst.
             This is the "can anyone else get in?" test. For async-blocking it
             shows the frozen loop: even /health waits.
  - threads: which threads answered (from the endpoints' "thread" field)

This script is itself an async program: ONE thread, ONE httpx.AsyncClient,
100 requests in flight at once with asyncio.gather. The client side of the
same idea.
"""

import argparse
import asyncio
import time

import httpx

BASE_URL = "http://127.0.0.1:8002"
ENDPOINTS = ["sync-sleep", "async-sleep", "async-blocking", "async-to-thread", "db-sleep"]
# Phase 2: real CPU work (one Argon2 hash each). They ignore --seconds.
HASH_ENDPOINTS = ["hash-blocking", "hash-to-thread"]


async def timed_get(client: httpx.AsyncClient, path: str, params: dict | None = None) -> tuple[float, dict]:
    started = time.perf_counter()
    response = await client.get(path, params=params)
    response.raise_for_status()
    return time.perf_counter() - started, response.json()


async def measure(client: httpx.AsyncClient, endpoint: str, requests: int, seconds: float) -> dict:
    started = time.perf_counter()

    # Create every request coroutine first (nothing runs yet)...
    burst = []
    for _ in range(requests):
        burst.append(timed_get(client, f"/lab/{endpoint}", {"seconds": seconds}))
    # ...then run them all at once in the background while we probe /health.
    burst_task = asyncio.gather(*burst)

    await asyncio.sleep(0.1)  # let the burst reach the server first
    health_time, _ = await timed_get(client, "/health")

    results = await burst_task
    total = time.perf_counter() - started

    slowest = 0.0
    threads = set()
    for took, body in results:
        slowest = max(slowest, took)
        threads.add(body["thread"])
    return {"endpoint": endpoint, "total": total, "slowest": slowest, "health": health_time, "threads": threads}


async def main(requests: int, seconds: float, only: list[str] | None) -> None:
    endpoints = only or ENDPOINTS
    # max_connections=None: the client must not become the bottleneck
    # (httpx allows 100 connections per client by default).
    limits = httpx.Limits(max_connections=None)
    timeout = httpx.Timeout(requests * seconds + 60)  # async-blocking really takes requests × seconds

    print(f"{requests} requests at once, each waiting {seconds} s\n")
    print(f"{'endpoint':<17} {'total':>8} {'slowest':>8} {'health':>8}  threads")
    for endpoint in endpoints:
        # A FRESH client for every burst. Found while building the lab: when
        # one client was reused, ~70 of 100 requests in the 2nd burst took 2 s
        # instead of 1 s. The client's pool of kept-alive connections queued
        # them, not the server. A new client each time removed it. Lesson: check
        # that your MEASURING tool isn't the bottleneck before trusting numbers.
        async with httpx.AsyncClient(base_url=BASE_URL, limits=limits, timeout=timeout) as client:
            await timed_get(client, "/health")  # check the server is there
            row = await measure(client, endpoint, requests, seconds)
        print(
            f"{row['endpoint']:<17} {row['total']:>7.2f}s {row['slowest']:>7.2f}s "
            f"{row['health']:>7.2f}s  {', '.join(sorted(row['threads']))}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sync vs async load test against /lab endpoints.")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--only", nargs="*", choices=ENDPOINTS + HASH_ENDPOINTS)
    arguments = parser.parse_args()
    asyncio.run(main(arguments.requests, arguments.seconds, arguments.only))
