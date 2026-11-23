# Phase 3: Organizer Event Management

## Phase Goal

Let a logged-in ORGANIZER create and manage their own events: drafts, the publish checklist, cancellation, ticket types and the agenda. Concepts:
- a **state machine** with explicit transitions;
- **ownership** by role;
- **row locks** against "check, then act" races;
- **N+1 queries**.

## What Was Implemented

**The state machine**

```text
DRAFT ──publish──> PUBLISHED ──cancel──> CANCELLED
  └──delete──> (gone)        only drafts; a published event is cancelled, never erased
```

- One table (`ALLOWED_FROM`) says which states each action may start from. Anything else is a **409**.
- **Editable:**
  - drafts: always;
  - published events: until they start, and an edit may never leave them incomplete;
  - cancelled events: never (read-only).
- **Database guards** (CHECK): `PUBLISHED ⇒ published_at`, `CANCELLED ⇒ cancelled_at`. New columns: `cancelled_at`, `cancellation_reason`.

**The publish checklist** (`publish_problems`) returns **every** problem at once as a 422 with an `errors` list:
- start in the future;
- a description;
- at least one ticket type;
- venue, address and city for in-person and hybrid events;
- a meeting link for online and hybrid events;
- sessions inside the event's time.

`AppError` can now carry an `errors` list (the same shape as validation errors).

**Endpoints** (ORGANIZER only; another organizer's event → 404)

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/organizer/events?status=` | my events, any status, with counts |
| POST | `/organizer/events` | a DRAFT (may be incomplete; must start in the future; `isFeatured` not allowed) |
| GET | `/organizer/events/{id}` | everything, incl. `meetingUrl`, `sold`, `updatedAt` |
| PATCH | `/organizer/events/{id}` | `null` clears optional fields; the merged result is validated |
| DELETE | `/organizer/events/{id}` | drafts only |
| POST | `/organizer/events/{id}/publish` | DRAFT → PUBLISHED, 422 with the full checklist |
| POST | `/organizer/events/{id}/cancel` | PUBLISHED → CANCELLED, `{"reason"}` |
| POST / PATCH / DELETE | `/organizer/events/{id}/ticket-types[/{ticketTypeId}]` | one kind per event; FREE costs 0, paid kinds cost > 0; capacity ≥ sold; price fixed once sold; no deleting sold types or a published event's last type |
| POST / PATCH / DELETE | `/organizer/events/{id}/sessions[/{sessionId}]` | must fit inside the event; shrinking the event around a session is refused |

**Tests:** 71 (18 new), including:
- a forced publish-vs-delete race;
- a query-count test for N+1.

## Backend Concepts Demonstrated

- **State machines**: a transition table, action endpoints (`POST /publish`) instead of `PATCH {"status": ...}`, and database CHECKs as the last guard
- **Validation in two layers**: Pydantic for one request's shape; the service for the merged event, its state and its children
- **Returning every problem at once** (a checklist) instead of one 422 at a time
- **Ownership** through the query (`WHERE organizer_id = me`), and children reached only through their event
- **"Check, then act" races** fixed with `SELECT ... FOR UPDATE`, and tests that **force** the race
- **N+1 queries**, prevented by `selectinload` and proven by counting statements
- **Server-generated values after UPDATE** in async (`eager_defaults=True`)

## Data Flow

```text
POST /organizer/events/{id}/publish        (logged in as an ORGANIZER)
  get_current_user -> require_role(ORGANIZER) -> get_current_organizer       (2 queries)
  OrganizerEventService.publish
    _load(lock=True):
      SELECT events WHERE id = ? AND organizer_id = me FOR UPDATE OF events   <- waits if someone else holds it
      SELECT ticket_types WHERE event_id IN (?)     (selectinload)
      SELECT schedule_sessions WHERE event_id IN (?)
    ALLOWED_FROM["publish"] contains DRAFT?      -> otherwise 409
    publish_problems(event, now)                 -> otherwise 422 + errors[]
    status = PUBLISHED, published_at = now
    commit: UPDATE events SET ... RETURNING updated_at   (eager_defaults), lock released
  -> the event appears in GET /api/v1/events
```

## Important Files

- `app/services/organizer_event_service.py`: the state machine, the checklist, every rule
- `app/repositories/organizer_event_repository.py`: ownership, `FOR UPDATE OF events`, the N+1 note, why `delete()` needs `await`
- `app/schemas/organizer_event.py`: request shapes and the two validation layers
- `app/api/routes/organizer_events.py`: why actions are POST endpoints
- `app/models/event.py` (CHECKs), `app/models/base.py` (`eager_defaults`)
- `alembic/versions/*_add_event_cancellation.py`: hand-written CHECKs
- `tests/test_organizer_events.py`

## Problems Found and Fixed During This Phase

1. **`MissingGreenlet` (500) on publish.**
   - `updated_at` is set by PostgreSQL during the UPDATE, so after commit SQLAlchemy had marked it expired. Reading it in the response needed a hidden SELECT, which async can't do.
   - Fixed with `eager_defaults=True` on `TimestampMixin`: `UPDATE ... RETURNING updated_at`.
   - This is the "server-generated values" rule from the Phase 2 notes, met for real.
2. **The new CHECK constraints caught the test fixture.** `make_event` created PUBLISHED events without `published_at`; 13 tests failed until the fixture set the timestamps. The constraints did exactly their job.
3. **Alembic didn't see the CHECK constraints** (autogenerate doesn't detect new CHECKs). Written by hand; `alembic check` can't catch this either.
4. **Two race tests that proved nothing.**
   - Experiment: switching off the row lock. The new publish-vs-delete test still passed 20 of 20 runs, and Phase 2's concurrent-refresh test passed 5 of 5.
   - In-process, `gather`ed requests barely overlap: the first usually finishes before the second reads.
   - Both tests now pause 0.2 s right after the locked read, so the requests really overlap.
   - Verified both ways:

     | Test | Lock on | Lock off |
     | --- | --- | --- |
     | publish vs delete | passes 3/3 | fails 3/3 with `(200, 204)`: a published event deleted |
     | concurrent refresh | passes 3/3 | fails 3/3 with `[200, 200]` |
5. **Query count confirmed exactly:** listing 1 or 6 events takes **5 statements**: user, organizer, events, ticket types, sessions.

## Interview Notes

- *"How do you model an order/event lifecycle?"*
  - An explicit state enum plus a table of allowed transitions.
  - One endpoint per action (`POST /publish`), each with its own rules.
  - DB constraints tying the state to its data.
  - 409 for an action that's impossible from the current state.
- *"PATCH validation pitfalls?"* Validating only the patch: `{"endsAt": ...}` must be compared with the stored `startsAt`. Validate the merged object.
- *"What's a check-then-act race and how do you fix it?"*
  - Two requests read the same state, both decide it's OK, both write.
  - Fix with `SELECT ... FOR UPDATE` (pessimistic), a conditional `UPDATE ... WHERE status = 'DRAFT'` (atomic), or a version column (optimistic).
- *"How do you know your concurrency test works?"* Break the code on purpose (remove the lock) and check that the test fails. Then put the lock back.
- *"What's N+1 and how do you catch it?"*
  - One query for the list, plus one per row for related data.
  - Prevent it with eager loading (`selectinload`).
  - Catch it with a test that counts queries for N=1 and N=many, and with `lazy="raise"`.

## Learning Checklist

- [ ] In Swagger, log in as `mobile-craft@evently.app`, create a HYBRID draft with no venue, and read the publish 422
- [ ] Finish it (ticket type, venue, link, description), publish it, and find it in `GET /api/v1/events`
- [ ] Remove `with_for_update` from `get_owned`, run `pytest -k publish_and_delete`, read the failure, and put it back
- [ ] Remove `selectinload(Event.sessions)` and run `pytest -k listing_uses`: what error do you get, and why not 1 + N queries?
- [ ] Explain why delete is refused for published events but allowed for drafts
- [ ] Remove `__mapper_args__` from `TimestampMixin` and run the publish test: find `updated_at` in the traceback

## Future Improvements

- **Phase 5:** attendees book tickets (`sold` goes up atomically); `meetingUrl` shown on tickets
- **Phase 6:** cancelling notifies every ticket holder (outbox, in the same transaction)
- An admin endpoint to feature events (`isFeatured`)
- Optimistic locking (`ETag` / `If-Match`) so two people editing one event don't overwrite each other's text
