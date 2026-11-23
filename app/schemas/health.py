"""Response of GET /health."""

from app.schemas.common import CamelModel


class HealthResponse(CamelModel):
    """Example: {"status": "ok", "database": "ok"}"""

    status: str
    database: str
