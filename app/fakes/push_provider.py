"""
A FAKE PUSH PROVIDER (Phase 6): a tiny separate web service that stands in for
Firebase Cloud Messaging / APNs, so the worker can be developed and tested
against something that behaves like a real remote service:

  - it's SLOW: every message takes `latency_seconds` (default 0.2 s), like a
    real network call to someone else's servers
  - it's UNRELIABLE: a share of requests (`failure_rate`) fail with 503
  - it DEDUPLICATES: a repeated Idempotency-Key is accepted again (200) but
    not delivered twice. Real providers offer the same (FCM's message ids,
    APNs' apns-collapse-id), because senders retry.

Run it next to the API:
    uvicorn app.fakes.push_provider:app --port 8003

Look at what it "delivered":   GET http://127.0.0.1:8003/v1/messages
Make it slow / flaky:          POST /v1/config {"latencySeconds": 0.5, "failureRate": 0.3}

Tests create their own instance with create_push_provider(...) and talk to it
in memory (httpx ASGITransport): no port, no network.
"""

import asyncio
import random
import uuid
from dataclasses import dataclass, field

from fastapi import FastAPI, Header, Response, status
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class Message(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    to: uuid.UUID  # a real provider would take a device token; we use the user id
    title: str
    body: str


class ProviderConfig(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    latency_seconds: float = Field(ge=0, le=10)
    failure_rate: float = Field(ge=0, le=1)


@dataclass
class ProviderState:
    latency_seconds: float = 0.2
    failure_rate: float = 0.0
    # Idempotency-Key -> the message delivered under it (each key delivered ONCE).
    delivered: dict[str, Message] = field(default_factory=dict)
    # Every request that reached us, including failures and repeats.
    requests: int = 0
    duplicates: int = 0
    # The most requests being handled at the same moment: shows the sender's fan-out.
    in_flight: int = 0
    max_in_flight: int = 0
    rng: random.Random = field(default_factory=random.Random)


def create_push_provider(latency_seconds: float = 0.2, failure_rate: float = 0.0, seed: int | None = None) -> FastAPI:
    provider = FastAPI(title="Fake push provider", description="Stands in for FCM / APNs (Phase 6).")
    state = ProviderState(latency_seconds=latency_seconds, failure_rate=failure_rate, rng=random.Random(seed))
    provider.state.push = state  # tests read the counters from here

    @provider.post("/v1/messages", status_code=status.HTTP_202_ACCEPTED)
    async def send_message(message: Message, response: Response, idempotency_key: str = Header(alias="Idempotency-Key")):
        state.requests += 1
        state.in_flight += 1
        state.max_in_flight = max(state.max_in_flight, state.in_flight)
        try:
            await asyncio.sleep(state.latency_seconds)  # "the network"
            if state.rng.random() < state.failure_rate:
                response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
                return {"error": "temporarily unavailable"}
            if idempotency_key in state.delivered:
                state.duplicates += 1
                response.status_code = status.HTTP_200_OK  # accepted again, NOT delivered twice
                return {"id": idempotency_key, "duplicate": True}
            state.delivered[idempotency_key] = message
            return {"id": idempotency_key, "duplicate": False}
        finally:
            state.in_flight -= 1

    @provider.get("/v1/messages")
    async def list_messages():
        results = []
        for key, message in state.delivered.items():
            results.append({"id": key, "to": str(message.to), "title": message.title, "body": message.body})
        return {
            "delivered": results,
            "requests": state.requests,
            "duplicates": state.duplicates,
            "maxInFlight": state.max_in_flight,
        }

    @provider.post("/v1/config")
    async def configure(config: ProviderConfig):
        state.latency_seconds = config.latency_seconds
        state.failure_rate = config.failure_rate
        return config

    return provider


# `uvicorn app.fakes.push_provider:app --port 8003`
app = create_push_provider()
