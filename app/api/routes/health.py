"""
GET /health: is the API up, and can it reach PostgreSQL?

The lab uses it as a "heartbeat": while /lab/async-blocking freezes the event
loop, even this tiny endpoint can't answer (scripts/lab_load_test.py measures it).
"""

from fastapi import APIRouter
from sqlalchemy import text

from app.api.deps import DbSession
from app.schemas import HealthResponse

router = APIRouter(tags=["Health"])


@router.get("/health", response_model=HealthResponse)
async def health_check(db: DbSession):
    try:
        await db.execute(text("SELECT 1"))
        database_status = "ok"
    except Exception:
        database_status = "unavailable"
    return HealthResponse(status="ok", database=database_status)
