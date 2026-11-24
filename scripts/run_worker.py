"""
Run the notification worker as its OWN process (Phase 6).

    uvicorn app.fakes.push_provider:app --port 8003    # terminal 1: the fake push provider
    python -m scripts.run_worker                       # terminal 2: this worker

Stop it with Ctrl+C (SIGINT) or `kill <pid>` (SIGTERM, what Docker and
Kubernetes send). Either way it finishes and records the current batch
before exiting: a GRACEFUL shutdown.

WHY A SEPARATE PROCESS (as SpendWise's worker service in Docker)?
The same worker can also run inside the API (NOTIFICATION_WORKER_ENABLED=true).
A separate process lets you:
  - scale API and worker independently (3 API processes, 1 worker, or 5
    workers on a busy evening: SKIP LOCKED keeps them from colliding)
  - restart or deploy one without the other
  - keep a slow push provider from ever competing with requests for the API's event loop
"""

import asyncio
import logging
import signal

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.core.logging import setup_logging
from app.core.push import PushClient, create_push_http_client
from app.services.notification_worker import NotificationWorker, worker_settings_from_config

logger = logging.getLogger("scripts.run_worker")


async def main() -> None:
    setup_logging(settings.log_level, settings.log_json)
    stop = asyncio.Event()

    # SIGNAL HANDLING the asyncio way: the handler only SETS the event, on the
    # loop. The worker notices it between batches. (A plain signal.signal()
    # handler could interrupt the code anywhere, even halfway through recording results.)
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signal_number, stop.set)

    push_http = create_push_http_client(settings.push_provider_url, settings.push_timeout_seconds)
    worker = NotificationWorker(SessionLocal, PushClient(push_http), worker_settings_from_config())
    logger.info("Sending to %s. Ctrl+C to stop.", settings.push_provider_url)
    try:
        await worker.run_forever(stop)
    finally:
        await push_http.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
