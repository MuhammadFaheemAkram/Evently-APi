# Phase 4: Discovery (Search, Cursor Paging, Saved Events, Bookmarks)

## Phase Goal

Make events findable the way the Android app's Discover and Search screens need. New concepts:
- **full-text search** in PostgreSQL;
- **cursor (keyset) pagination**;
- more filters;
- **per-user state on shared content**: saved events, session bookmarks, and the `isSaved` / `isBookmarked` flags.

Measure that the indexes actually help.

## What Was Implemented

**Search** (`GET /events?q=...`)
- **Generated column** `events.search_vector`. PostgreSQL computes it from the title (weight A), the description (B), and venue + city + organizer (C). A **GIN index** covers it.
- `websearch_to_tsquery` understands what people type into search boxes: `android workshop`, `"exact phrase"`, `music -live`, `android or kotlin`. Odd input never causes an error.
- **Stemming:**
  - "workshops" finds "Workshop";
  - capital letters don't matter;
  - stop words ("the", "in") are ignored.
- **`events.organizer_name`:** a **denormalized** copy of the organizer's name, because a generated column can only read its own row.
  - Copied when an event is created.
  - Updated for all of an organizer's events when they rename, in the same transaction.
  - NOT NULL, so forgetting to set it fails loudly.

**Filters:**
- new: `price` (FREE = no paid ticket type, PAID = at least one, using `EXISTS`) and `location` (ONLINE / OFFLINE / HYBRID);
- existing: category, city, featured, from/to and includePast, all combinable with `q`.

**Cursor paging** (replaces Phase 1's `offset` / `total`)
- Response `{items, nextCursor, limit}`; send `?cursor=<nextCursor>` with the same filters. `nextCursor` is null on the last page.
- `WHERE (starts_at, id) > (cursor) ORDER BY starts_at, id LIMIT limit + 1`; the extra row tells us whether there's a next page.
- The index is now `(starts_at, id)` (partial, published only).
- Cursors are opaque base64. A broken one → 422 on the field `cursor`.
- This **changes the API**: `total` and `offset` are gone. Nothing uses them yet; the Android app connects in Phase 8.

**Per-user state**
- Tables `saved_events (user_id, event_id)` and `session_bookmarks (user_id, session_id)`:
  - the composite primary key is the pair;
  - `CASCADE` both ways.
- `PUT` / `DELETE /me/saved-events/{eventId}` and `/me/bookmarks/{sessionId}`:
  - **idempotent** (`ON CONFLICT DO NOTHING`; deleting something that's not there is still 204);
  - only for published events and their sessions (404 otherwise).
- `GET /me/saved-events`: the same filters and cursor as `/events`.
- `GET /me/bookmarks`: "my agenda" across events, with each session's event title.
- **Optional login on public endpoints** (`OptionalUser`):
  - no token → anonymous, flags false;
  - a valid token → `isSaved` on events and `isBookmarked` on sessions;
  - a **bad** token → 401 (not silently anonymous).
- The flags cost **one query per page** (`WHERE event_id IN (...)`), never one per event.

**Tools:** `scripts/explain_search.py` inserts N fake events in a transaction, runs `EXPLAIN ANALYZE`, and rolls back.

**Tests:** 92 (21 new).

## Measured (`python -m scripts.explain_search`)

| Query | 50,000 events | 200,000 events | Plan |
| --- | --- | --- | --- |
| Search "robotics", GIN index | **0.99 ms** | **1.30 ms** | Bitmap Index Scan on `ix_events_search_vector` |
| Search, index use switched off | 5.27 ms | 33.25 ms | (Parallel) Seq Scan: every row |
| Page 2,001 with `OFFSET 40000` | 5.33 ms | 17.56 ms | Index Scan, then 40,000 rows thrown away |
| Page 2,001 with the cursor | **0.020 ms** | **0.035 ms** | Index Scan starting at the cursor |

- **Search:** the index keeps it near 1 ms while the table grows; without it, the time grows with the table.
- **Paging:** the cursor reads 21 rows whatever the page; OFFSET reads and discards everything before the page.
- With only the 10 demo events, PostgreSQL ignores both indexes (correctly): that's why the script uses fake data.

| Per page | Queries |
| --- | --- |
| Event list with `isSaved`, 1 or 8 events | **4**: user, events + organizers, ticket types, saved flags |

## Backend Concepts Demonstrated

- Full-text search: tsvector / tsquery, stemming, weights, GIN (inverted) indexes, `websearch_to_tsquery`
- Generated (computed) columns, and why they can't read other tables
- Denormalization for search, and keeping the copy in sync
- Keyset pagination vs offset: correctness while data changes, and speed at depth
- Row-value comparison `(a, b) > (x, y)` with a matching composite index
- `EXISTS` subqueries (`relationship.any()`)
- Per-user state on shared content: link tables, composite keys, flags in one query
- Idempotent PUT / DELETE
- Optional authentication, and why responses that vary by user need `Cache-Control: private` / `Vary`
- Measuring with `EXPLAIN ANALYZE` on realistic data

## Data Flow

```text
GET /api/v1/events?q=guild kotlin&price=FREE&limit=20&cursor=eyJz...     (Authorization: Bearer ...)
  get_optional_user        -> token present -> SELECT user                            (query 1)
  EventFilters             -> cursor decodes? (422 if not)
  EventRepository.list_published
    WHERE status = 'PUBLISHED' AND ends_at > now()
      AND search_vector @@ websearch_to_tsquery('english', 'guild kotlin')
      AND NOT EXISTS (SELECT 1 FROM ticket_types WHERE event_id = events.id AND price > 0)
      AND (starts_at, id) > ('2026-11-28T18:00:00Z', '...')
    ORDER BY starts_at, id LIMIT 21   JOIN organizers                                 (query 2)
    + selectinload ticket_types IN (...)                                              (query 3)
  EventService: 21 rows -> show 20, nextCursor = encode(row 20)
  UserStateRepository.saved_event_ids(user, [20 ids])                                (query 4)
  -> {"items": [... "isSaved": true ...], "nextCursor": "eyJz...", "limit": 20}
```

## Important Files

- `app/models/event.py`: `search_vector` (Computed + GIN), `organizer_name` (the denormalization note), the `(starts_at, id)` index
- `app/core/cursor.py`: offset vs cursor, explained
- `app/repositories/event_repository.py`: search, filters, the row comparison
- `app/repositories/user_state_repository.py`: idempotent writes, flags in one query
- `app/models/user_state.py`: link tables with composite keys
- `app/api/deps.py` (`get_optional_user`), `app/api/routes/me.py` (why PUT/DELETE)
- `scripts/explain_search.py`
- `tests/test_discovery.py`, `tests/test_me.py`

## Problems Found and Fixed During This Phase

1. **Search gave wrong answers across tables.**
   - What went wrong:
     - The first version matched the event's text and the organizer's name **separately** and OR-ed the results.
     - So `guild -android` returned the Android event: the organizer name alone matched "guild, not android".
     - And `guild kotlin` would have found nothing: no single source has both words.
   - Fixed with one search document per event that includes the organizer's name, via the denormalized `organizer_name`.
   - The migration wasn't committed yet, so it was rolled back on the dev database and regenerated. It now adds the column nullable, backfills it from `organizers`, then sets NOT NULL.
2. **`asyncio.gather` left a query running.** The test proving "one session = one query at a time" first used `gather`.
   - The second query failed, but gather does **not** cancel the first.
   - Closing the session under the still-running query then raised `IllegalStateChangeError`.
   - `asyncio.TaskGroup` cancels the remaining tasks and waits for them, so the test now uses it (`ExceptionGroup` + `group_contains`).
3. **Three Phase 1–3 tests relied on `total` / `offset`.** Rewritten for cursor paging.

## Interview Notes

- *"Offset or cursor pagination?"*
  - Offset is simple and allows jumping to page N, but repeats or skips items when data changes between pages, and gets slower with depth (measured: 17.6 ms vs 0.035 ms at row 40,000).
  - Cursor (keyset) is stable and constant-time, but only goes forward or backward.
  - Use cursors for feeds and infinite scroll.
- *"Why is `id` in the cursor?"* The sort key must be unique, or rows with equal start times can repeat or vanish between pages.
- *"How does full-text search differ from `LIKE '%term%'`?"*
  - It matches words (stemmed, stop words removed) instead of letter sequences.
  - It can be indexed with GIN (a leading-wildcard `LIKE` can't use a B-tree).
  - It supports ranking.
  - For typos, add `pg_trgm`; at large scale, a search engine (OpenSearch, Typesense).
- *"How do you show 'saved' on a public list without N+1?"* One `IN (...)` query for the page's ids, merged in memory. The shared event data stays cacheable; only the flags are per user.
- *"Why PUT for 'save'?"* It's a yes/no state, so repeating it must be harmless. Mobile clients retry.
- *"Denormalization trade-off?"* Faster or simpler reads (here: an indexable search document) in exchange for keeping copies in sync. Make every write path explicit, and fail loudly (NOT NULL) when one forgets.

## Learning Checklist

- [ ] Run `python -m scripts.explain_search --events 200000` and explain each plan
- [ ] Run `SELECT title, search_vector FROM events LIMIT 3;` in psql and find the stemmed words and weights
- [ ] Walk `GET /api/v1/events?limit=3` page by page in Swagger using `nextCursor`
- [ ] Decode a cursor: `echo '<cursor>==' | base64 -d`
- [ ] Log in as `attendee@evently.app`, save an event, and compare `isSaved` with and without the Authorization header
- [ ] Explain why `GET /events` with a garbage token is a 401, not an anonymous answer

## Future Improvements

- **Phase 5:** `isRsvped` on events, and the RSVP-status filter (needs tickets)
- Relevance ordering (`ts_rank`) for searches. Hard to combine with keyset cursors, because a rank isn't a stable, unique key.
- Typo tolerance with `pg_trgm`; "this weekend" / "today" filters in the user's time zone
- `Cache-Control` headers on public endpoints
