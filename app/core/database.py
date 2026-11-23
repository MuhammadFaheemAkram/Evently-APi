"""
Database connection setup (ASYNC). Compare with SpendWise's app/core/database.py.

The same three objects as in SpendWise, in their async versions:

    SpendWise (sync)                      Evently (async)
    -------------------------------       -----------------------------------
    create_engine(...)                    create_async_engine(...)
    sessionmaker(...)  -> Session         async_sessionmaker(...) -> AsyncSession
    with SessionLocal() as session:       async with SessionLocal() as session:
    db.execute(...) / db.commit()         await db.execute(...) / await db.commit()

WHAT "AWAIT db.execute()" REALLY DOES
-------------------------------------
asyncpg sends the SQL to PostgreSQL and then the coroutine SUSPENDS. While
PostgreSQL works, the event loop's one thread runs other requests. When the
answer arrives on the socket, the loop resumes this coroutine right after
the `await`. In SpendWise the same moment left a whole thread blocked.

Android analogy: engine + SessionLocal ~ the Room database builder,
AsyncSession ~ a DAO whose methods are all `suspend fun`.
"""

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings


# POOL SIZE IN AN ASYNC APP (compare with SpendWise's deadlock note)
# ------------------------------------------------------------------
# SpendWise had to follow "pool_size + max_overflow >= 40", because 40 THREADS
# could each wait for a connection while holding the thread that would have
# returned one. Async has no thread pool for endpoints, so that deadlock
# can't happen. The pool is now simply THE limit on concurrent database work:
#   - 1,000 requests at once, 20 connections -> 20 query, 980 wait in line
#     (cheaply: a waiting coroutine is a small object, not a thread)
#   - a request that waits longer than pool_timeout gets a 503 "busy" (see
#     app/core/exceptions.py) instead of hanging forever
# The size is chosen by what POSTGRESQL can handle: max_connections is 100
# by default, shared by every process of every app on that server.
#
# TIME ZONE = UTC (as in SpendWise). psycopg took "options=-c timezone=UTC";
# asyncpg takes the same setting as `server_settings`. Different driver,
# different keyword: one of the small things that change with the driver.
def create_db_engine(database_url: str) -> AsyncEngine:
    """Engine factory shared by the app and the tests, so both behave the same."""
    return create_async_engine(
        database_url,
        echo=settings.sql_echo,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_seconds,
        connect_args={"server_settings": {"timezone": "UTC"}},
    )


engine = create_db_engine(settings.database_url)

# expire_on_commit=False is REQUIRED in async code, not just convenient.
# With True (the default), commit() marks every loaded object "stale", and
# the next `event.title` would quietly run a SELECT to reload it. Sync code
# can do that hidden query. Async code can't: there is no `await` in
# `event.title`, so SQLAlchemy raises MissingGreenlet instead.
#
# autoflush=False -> SQL is sent only when WE call flush()/commit().
SessionLocal = async_sessionmaker(
    bind=engine,
    autoflush=False,
    expire_on_commit=False,
)


async def get_db() -> AsyncIterator[AsyncSession]:
    """
    One database session for ONE request.

    `async with` opens the session and GUARANTEES it is closed afterwards
    (connection returned to the pool), even if the endpoint raised an error.
    Closing needs `await` too: giving a connection back may talk to PostgreSQL
    (it rolls back anything left open).

    RULE: never share one AsyncSession between tasks running at the same time
    (e.g. two queries inside asyncio.gather). A session uses ONE connection,
    and a connection runs ONE query at a time; SQLAlchemy raises an error if
    you try. Parallel queries need one session each.
    """
    async with SessionLocal() as session:
        yield session
