"""
Request middleware (carried over from SpendWise Phase 7): runs around EVERY request.

    request in  -> pick a request id -> call the endpoint -> add X-Request-ID
                   to the response -> log one line: method, path, status, time

The REQUEST ID ties everything about one request together: the log lines
it produced, and the error the app received. When a user reports
"saving failed", the app can show or send the X-Request-ID from the
response, and you can find exactly that request in the logs.

If the client sends its own X-Request-ID (e.g. the Android app generating
one per call, or a load balancer), we keep it, so the same id appears on
both sides. It must look like an id (letters, digits, - _ .; max 64);
anything else is replaced, so nobody can inject fake text into our logs.

Android analogy: an OkHttp Interceptor, but on the server side.
"""

import logging
import re
import time
import uuid

from fastapi import Request, Response

from app.core.logging import request_id_var

REQUEST_ID_HEADER = "X-Request-ID"
VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

logger = logging.getLogger("app.requests")


def choose_request_id(incoming: str | None) -> str:
    if incoming is not None and VALID_REQUEST_ID.match(incoming):
        return incoming
    return uuid.uuid4().hex


async def request_context_middleware(request: Request, call_next) -> Response:
    """
    `async def`: FastAPI's middleware API is async (in SpendWise too).
    `await call_next(request)` runs the rest of the app; while the endpoint
    waits, this request is suspended here and the loop serves others.

    The time we log is WALL-CLOCK time, including time spent waiting (for
    PostgreSQL, or for a free connection), not CPU time.
    """
    request_id = choose_request_id(request.headers.get(REQUEST_ID_HEADER))
    request_id_var.set(request_id)
    started = time.perf_counter()

    try:
        response = await call_next(request)
    except Exception:
        # An unexpected error: the 500 handler (app/core/exceptions.py)
        # logs the traceback and builds the response. Just log the line here.
        log_request(request, 500, started)
        raise

    response.headers[REQUEST_ID_HEADER] = request_id
    log_request(request, response.status_code, started)
    return response


def log_request(request: Request, status_code: int, started: float) -> None:
    # NOTE: this is the time until the response STARTS. For a streaming
    # response (Server-Sent Events, Phase 7) the body is still being sent after this, so
    # the logged time doesn't include the download itself.
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    # The path only, never the query string: it can contain search text or
    # other personal data. (And never headers: Authorization holds the token.)
    path = request.url.path
    logger.info(
        "%s %s %s %sms",
        request.method,
        path,
        status_code,
        duration_ms,
        extra={"method": request.method, "path": path, "status": status_code, "duration_ms": duration_ms},
    )
