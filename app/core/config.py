"""
Application settings, loaded from environment variables or the `.env` file.

Android analogy: BuildConfig / local.properties. Values that change per
environment (dev, test, production) live here, never hard-coded in the code.
"""

from pathlib import Path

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
