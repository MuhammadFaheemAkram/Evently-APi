"""
Application entry point.

Run (project root, virtual env active):
    fastapi dev app/main.py --port 8002

Docs:  http://127.0.0.1:8002/docs
(8000 = movie-explorer-api, 8001 = spendwise-api, so all three can run together.)

ONE PROCESS, ONE EVENT LOOP
Uvicorn starts ONE event loop on the main thread. Every `async def` endpoint
runs on it, taking turns at each `await`. A `def` endpoint (only the lab's
/lab/sync-sleep here) is sent to the thread pool instead. To use more CPU
cores you run more processes (`--workers 4`), each with its own loop and
its own connection pool (Phase 7).
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.api.routes import health, lab
from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.core.live_seats import LiveSeatsHub
from app.core.exceptions import register_exception_handlers
from app.core.logging import setup_logging
from app.core.middleware import request_context_middleware
from app.core.push import PushClient, create_push_http_client
from app.services.notification_worker import NotificationWorker, worker_settings_from_config

# Configure logging FIRST, so everything below can log.
setup_logging(settings.log_level, settings.log_json)
logger = logging.getLogger(__name__)


# How long shutdown waits for the worker to finish its current batch.
WORKER_SHUTDOWN_GRACE_SECONDS = 15


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """
    Startup before `yield`, shutdown after it (as in SpendWise Phase 6).

    PHASE 6: THE WORKER AS AN asyncio TASK (when NOTIFICATION_WORKER_ENABLED=true)
    SpendWise ran its scheduler in a THREAD. Here it's a TASK on the same
    event loop as the requests: it awaits the database and the push
    provider like any request, and costs no thread. (Its CPU work is tiny;
    heavy CPU work would belong in a process, see Phase 2.)

    GRACEFUL SHUTDOWN, in order:
      1. stop.set()       "finish what you're doing, don't start a new batch"
      2. wait (max 15 s)  the current batch is sent AND recorded
      3. only if it's still running after that: task.cancel() (CancelledError
         is raised at its current `await`; claimed rows come back later
         through their lease, so nothing is lost, at worst sent twice, which
         the provider's idempotency key absorbs)
      4. close the HTTP client, then the database pool
    Cancelling straight away would leave rows in SENDING until the lease
    expires, and might cut a push after the provider accepted it.
    """
    if settings.lab_enabled:
        logger.warning("LAB endpoints are ON (/lab/...). Never enable them in production.")

    worker_task: asyncio.Task | None = None
    stop = asyncio.Event()
    push_http = None
    if settings.notification_worker_enabled:
        push_http = create_push_http_client(settings.push_provider_url, settings.push_timeout_seconds)
        worker = NotificationWorker(SessionLocal, PushClient(push_http), worker_settings_from_config())
        # Keep a reference: asyncio only keeps WEAK references to tasks, and a
        # task nobody references can be garbage-collected mid-run.
        worker_task = asyncio.create_task(worker.run_forever(stop), name="notification-worker")

    # Phase 7: one LISTEN connection per process for live seats (app/core/live_seats.py).
    live_hub = None
    if settings.live_seats_enabled:
        live_hub = LiveSeatsHub(settings.database_url, SessionLocal)
        await live_hub.start()
        app.state.live_seats = live_hub

    yield  # the app serves requests while we're paused here

    if live_hub is not None:
        await live_hub.stop()

    if worker_task is not None:
        stop.set()
        try:
            await asyncio.wait_for(worker_task, timeout=WORKER_SHUTDOWN_GRACE_SECONDS)
        except TimeoutError:
            logger.warning("Notification worker didn't stop in time; cancelling it.")
            # wait_for already cancelled it on timeout; nothing else to do.
    if push_http is not None:
        await push_http.aclose()
    await engine.dispose()


app = FastAPI(
    lifespan=lifespan,
    title=settings.app_name,
    version="0.1.0",
    description="Async FastAPI backend for the Evently Android app (events, organizers, RSVPs, tickets).",
)

register_exception_handlers(app)
app.middleware("http")(request_context_middleware)
app.include_router(health.router)
app.include_router(api_router, prefix=settings.api_v1_prefix)

# Development only: the router isn't registered at all unless LAB_ENABLED=true,
# so in production /lab/... is a plain 404 and doesn't appear in /docs.
if settings.lab_enabled:
    app.include_router(lab.router)

# EC2, behind https://<domain>/<app>/: Swagger's Authorize posts to the login
# URL under that prefix, not the site's root (app/core/openapi_paths.py).
from app.core.openapi_paths import serve_openapi_with_prefix  # noqa: E402

serve_openapi_with_prefix(app)
