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
