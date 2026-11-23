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

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.api.routes import health, lab
from app.core.config import settings
from app.core.database import engine
from app.core.exceptions import register_exception_handlers
from app.core.logging import setup_logging
from app.core.middleware import request_context_middleware

# Configure logging FIRST, so everything below can log.
setup_logging(settings.log_level, settings.log_json)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """
    Startup before `yield`, shutdown after it (as in SpendWise Phase 6).

    ASYNC: shutdown now really awaits something. engine.dispose() closes
    every pooled connection politely (each close is a small network
    conversation with PostgreSQL), instead of just dropping them when the
    process dies. Phase 6 starts and stops the background worker here too.
    """
    if settings.lab_enabled:
        logger.warning("LAB endpoints are ON (/lab/...). Never enable them in production.")
    yield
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
