"""
Application settings, loaded from environment variables or the `.env` file.

Android analogy: BuildConfig / local.properties. Values that change per
environment (dev, test, production) live here, never hard-coded in the code.
"""

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# app/core/config.py -> go up 3 levels to reach the project root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    """Each attribute is read from the env variable with the same (upper-case) name."""

    app_name: str = "Evently API"

    # Log every SQL statement. Turn on while learning to SEE what the ORM sends.
    sql_echo: bool = False

    # Required (no default): the app refuses to start without it.
    # ASYNC: the URL names the async driver: postgresql+asyncpg://...
    database_url: str

    # Only needed by the test suite.
    test_database_url: str | None = None

    # Connection pool (see app/core/database.py for why the rule from SpendWise,
    # "pool >= 40 threads", no longer applies in an async app).
    db_pool_size: int = 10
    db_max_overflow: int = 10
    # How long a request may WAIT for a free connection before giving up (503).
    db_pool_timeout_seconds: float = 10

    # All business endpoints live under this prefix, e.g. /api/v1/events.
    api_v1_prefix: str = "/api/v1"

    # --- Authentication (Phase 2), as in SpendWise -------------------------
    # Signs the access tokens. Required, at least 32 characters.
    jwt_secret_key: str = Field(min_length=32)
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 30

    # How many Argon2 hashes may run at the same time (see app/core/security.py).
    # Each hash already uses 4 CPU lanes, so about cores ÷ 4 keeps CPU free
    # for the event loop. 2 suits this 11-core Mac.
    password_hash_concurrency: int = Field(default=2, ge=1)

    # Only used by scripts/seed_demo_data.py for the demo logins.
    demo_user_password: str | None = None

    # --- Notifications (Phase 6) -------------------------------------------
    # Run the outbox worker inside the API process (an asyncio task started in
    # the lifespan). Off = run `python -m scripts.run_worker` separately.
    notification_worker_enabled: bool = False
    notification_poll_seconds: float = Field(default=2.0, gt=0)
    notification_batch_size: int = Field(default=50, ge=1, le=500)
    # How many pushes may be IN FLIGHT at once (the fan-out limit).
    notification_concurrency: int = Field(default=20, ge=1)
    # How long a claimed row belongs to one worker before another may take it over.
    notification_lease_seconds: float = Field(default=60, gt=0)
    notification_max_attempts: int = Field(default=5, ge=1)
    # Backoff after a failed push: base x 2^(attempt - 1), plus random jitter.
    notification_retry_base_seconds: float = Field(default=2.0, gt=0)
    # The push provider (a FAKE one in this project: app/fakes/push_provider.py).
    push_provider_url: str = "http://127.0.0.1:8003"
    push_timeout_seconds: float = Field(default=5.0, gt=0)

    # --- Live seats (Phase 7): LISTEN/NOTIFY + Server-Sent Events -----------
    live_seats_enabled: bool = True
    live_heartbeat_seconds: float = Field(default=15.0, gt=0)

    # --- Rate limits (Phase 7), requests per minute -------------------------
    rate_limit_enabled: bool = True
    login_limit_per_ip_per_minute: int = Field(default=20, ge=1)
    login_limit_per_email_per_minute: int = Field(default=5, ge=1)
    rsvp_limit_per_user_per_minute: int = Field(default=10, ge=1)

    # Logging: LOG_JSON=true for servers (one JSON object per line).
    log_level: str = "INFO"
    log_json: bool = False

    # Phase 1: the sync-vs-async LAB endpoints (/lab/...). Development only:
    # they exist to be slow on purpose, so never switch them on in production.
    lab_enabled: bool = False

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
    )


# One shared instance: `from app.core.config import settings`
settings = Settings()
