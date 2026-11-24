"""
CURSOR (KEYSET) PAGINATION (Phase 4).

OFFSET PAGING (Phase 1, SpendWise) asks "skip 20, give me the next 20". If a
new event is published between page 1 and page 2, every later event moves
down one place: the last event of page 1 shows up AGAIN at the top of page 2.
If one is removed, an event is skipped and never shown. Big offsets are also
slow: PostgreSQL still reads and throws away every skipped row.

CURSOR PAGING asks "give me the 20 that come AFTER this exact event":

    WHERE (starts_at, id) > ('2026-11-27T18:00:00Z', '4887c71d-...')
    ORDER BY starts_at, id
    LIMIT 21                  -- one extra row tells us whether there's a next page

The position is a VALUE, not a count, so inserts and deletes elsewhere can't
shift it. And with an index on (starts_at, id) it's a single index range scan,
however deep you scroll.

`id` is part of the key because start times aren't unique (two events at
18:00). The pair is, so "after" is always exact.

The cursor the client receives is OPAQUE: base64 of a small JSON. The app just
sends back `nextCursor`; it shouldn't read or build it. (It isn't secret
either: it only says where you are in a public list. If it were, we'd sign it.)

Android analogy: Paging 3's `PagingSource` with a key of `nextKey`. Our
nextCursor is exactly that key.
"""

import base64
import json
import uuid
from datetime import datetime


def encode_cursor(starts_at: datetime, event_id: uuid.UUID) -> str:
    payload = json.dumps({"s": starts_at.isoformat(), "i": str(event_id)}, separators=(",", ":"))
    # urlsafe: no "+" or "/" (which would need escaping in ?cursor=); padding "=" dropped too.
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    """Raises ValueError for anything that isn't a cursor we made (-> 422)."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
        starts_at = datetime.fromisoformat(payload["s"])
        event_id = uuid.UUID(payload["i"])
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError("Invalid cursor. Use the nextCursor value from the previous page.") from error
    if starts_at.tzinfo is None:
        raise ValueError("Invalid cursor. Use the nextCursor value from the previous page.")
    return starts_at, event_id
