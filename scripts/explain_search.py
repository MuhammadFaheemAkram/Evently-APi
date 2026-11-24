"""
MEASURE the Phase 4 indexes on a realistic amount of data.

    python -m scripts.explain_search              # 50,000 events
    python -m scripts.explain_search --events 200000

Everything happens inside ONE transaction that is ROLLED BACK at the end: the
fake events are never saved, and your demo data is untouched.

It compares, with EXPLAIN ANALYZE (PostgreSQL runs the query and reports its
plan and real time):
  1. full-text search  with the GIN index   vs   with index use switched off
  2. page 2,001: OFFSET 40,000              vs   the cursor (starts_at, id) > (...)

Why 50,000 rows: with the 10 demo events PostgreSQL ignores indexes (reading
10 rows directly is faster than consulting an index). Indexes only show their
value on real amounts of data.
"""

import argparse
import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.database import engine

UPCOMING = "status = 'PUBLISHED' AND ends_at > now()"
SEARCH = f"""
    SELECT id FROM events
    WHERE {UPCOMING} AND search_vector @@ websearch_to_tsquery('english'::regconfig, 'robotics')
    ORDER BY starts_at, id LIMIT 21
"""
OFFSET_PAGE = f"SELECT id FROM events WHERE {UPCOMING} ORDER BY starts_at, id LIMIT 21 OFFSET 40000"
CURSOR_PAGE = f"""
    SELECT id FROM events
    WHERE {UPCOMING} AND (starts_at, id) > (:starts_at, :id)
    ORDER BY starts_at, id LIMIT 21
"""


async def explain(connection: AsyncConnection, label: str, sql: str, params: dict | None = None) -> None:
    rows = (await connection.execute(text("EXPLAIN (ANALYZE, BUFFERS) " + sql), params or {})).scalars().all()
    # Plan STEPS are the first line and every line with "->"; the others are details.
    plan_nodes = []
    for number, line in enumerate(rows):
        if number == 0 or "->" in line:
            step = line.strip().removeprefix("->").strip()
            plan_nodes.append(step.split("  (")[0])
    execution = next(line for line in rows if line.startswith("Execution Time"))
    print(f"{label:<40} {execution.removeprefix('Execution Time: '):>12}   plan: {' > '.join(plan_nodes)}")


async def main(count: int) -> None:
    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            print(f"Inserting {count:,} fake events (1 in 1,000 mentions 'robotics')...")
            await connection.execute(
                text(
                    """
                    INSERT INTO events (id, organizer_id, organizer_name, title, description, category, status,
                                        starts_at, ends_at, location_type, city, is_featured, published_at)
                    SELECT gen_random_uuid(), o.id, o.name,
                           'Meetup ' || g || CASE WHEN g % 1000 = 0 THEN ' robotics' ELSE '' END,
                           'Generated description number ' || g,
                           'TECHNOLOGY', 'PUBLISHED',
                           now() + (g || ' minutes')::interval,
                           now() + (g || ' minutes')::interval + interval '2 hours',
                           'OFFLINE', 'San Francisco', false, now()
                    FROM generate_series(1, :count) AS g
                    CROSS JOIN LATERAL (SELECT id, name FROM organizers ORDER BY name LIMIT 1) AS o
                    """
                ),
                {"count": count},
            )
            # Fresh statistics, so the planner knows the table is big now.
            await connection.execute(text("ANALYZE events"))

            print("\n1. Full-text search for 'robotics'")
            await explain(connection, "   with the GIN index", SEARCH)
            await connection.execute(text("SET LOCAL enable_bitmapscan = off"))
            await connection.execute(text("SET LOCAL enable_indexscan = off"))
            await explain(connection, "   index use switched off", SEARCH)
            await connection.execute(text("SET LOCAL enable_bitmapscan = on"))
            await connection.execute(text("SET LOCAL enable_indexscan = on"))

            print("\n2. Page 2,001 of 20 (rows 40,001-40,020)")
            await explain(connection, "   OFFSET 40000", OFFSET_PAGE)
            row = (
                await connection.execute(
                    text(f"SELECT starts_at, id FROM events WHERE {UPCOMING} ORDER BY starts_at, id OFFSET 39999 LIMIT 1")
                )
            ).one()
            await explain(connection, "   cursor (starts_at, id) > (...)", CURSOR_PAGE, {"starts_at": row[0], "id": row[1]})
        finally:
            await transaction.rollback()
            print("\nRolled back: no fake events were kept.")
    await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="EXPLAIN ANALYZE the Phase 4 indexes.")
    parser.add_argument("--events", type=int, default=50_000)
    asyncio.run(main(parser.parse_args().events))
