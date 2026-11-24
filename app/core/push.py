"""
The push client (Phase 6): how the worker talks to the push provider.

ONE SHARED httpx.AsyncClient for the whole process, created at startup and
closed at shutdown. It keeps a POOL of open connections to the provider, so
200 pushes don't open 200 TCP (and TLS) connections. (Android: one OkHttpClient
for the whole app, never one per request.)

Every push sends `Idempotency-Key: <notification id>`. The worker delivers
AT LEAST ONCE (a crash after the provider accepted but before we recorded
SENT means sending again), and the key lets the provider drop the repeat.
"""

import uuid

import httpx


class PushError(Exception):
    """The provider didn't accept the message (network error, timeout, 4xx/5xx)."""


def create_push_http_client(
    base_url: str,
    timeout_seconds: float,
    transport: httpx.AsyncBaseTransport | None = None,
    max_connections: int = 100,
) -> httpx.AsyncClient:
    """`transport` lets tests send straight into a fake provider app in memory."""
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=timeout_seconds,
        transport=transport,
        limits=httpx.Limits(max_connections=max_connections),
    )


class PushClient:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http

    async def send(self, notification_id: uuid.UUID, user_id: uuid.UUID, title: str, body: str) -> None:
        try:
            response = await self.http.post(
                "/v1/messages",
                json={"to": str(user_id), "title": title, "body": body},
                headers={"Idempotency-Key": str(notification_id)},
            )
        except httpx.HTTPError as error:
            # Timeouts, refused connections, dropped connections: all "try again later".
            raise PushError(f"{type(error).__name__}: {error}") from error
        if response.status_code >= 400:
            raise PushError(f"Push provider answered HTTP {response.status_code}")
