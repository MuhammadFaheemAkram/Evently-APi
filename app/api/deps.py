"""
FastAPI dependencies (dependency injection), as in SpendWise.

ASYNC: get_db() is an ASYNC generator, so FastAPI runs it on the event loop.
SpendWise's sync get_db ran in a worker thread.

get_event_service only builds an object and never waits. It's still
`async def`: FastAPI runs every plain `def` dependency in the THREAD POOL
(the 40 threads), a small hop on every request. In an async app, a dependency
that never blocks should be `async def`, so it runs directly on the loop.

Phase 2 adds CurrentUser and role checks here.
"""

from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.services import EventService

# "An AsyncSession, created by get_db()".
DbSession = Annotated[AsyncSession, Depends(get_db)]


async def get_event_service(db: DbSession) -> EventService:
    return EventService(db)


EventServiceDep = Annotated[EventService, Depends(get_event_service)]
