# Phase 2: Users, Roles and Auth (Async)

## Phase Goal

Add accounts and sessions (SpendWise's JWT + rotating refresh tokens, now async) and **roles**: attendees, organizers and admins can do different things.

The async lesson of the phase is **CPU work**. Password hashing is slow on purpose, and in an async server, slow CPU work on the event loop stops every other request. Moving it to a thread wasn't enough on its own; the measurements show why.

## What Was Implemented

**Tables** (one migration, downgrade tested)
- `users`:
  - email (unique, lower-case), full name, avatar URL, Argon2 hash;
  - **`role`** (`ATTENDEE` / `ORGANIZER` / `ADMIN`, a PostgreSQL enum);
  - `is_active`, time zone.
- `refresh_tokens`: as in SpendWise 8A (SHA-256 hash, family, rotation, reuse detection).
- `organizers.user_id`:
  - nullable and unique, the login that manages the profile;
  - `ON DELETE SET NULL` keeps the organizer and its public events if the user is deleted;
  - nullable, so the existing organizers needed no backfill.

**Auth** (`/api/v1/auth`, same contract as SpendWise)
- `register`: always creates an **ATTENDEE**. A `role` field is **rejected (422)**, not ignored.
- `login`: form data. The same 401 message and the same work for an unknown email as for a wrong password.
- `refresh` (rotation, reuse → the whole login is revoked) and `logout` (always 204).
- `GET /me` (now includes `role`) and `PATCH /me` (name, avatar, time zone; `null` clears the avatar; never the role).

**Roles**
- `require_role(...)`: a dependency factory. Plus `AdminUser`, `OrganizerUser`, and `CurrentOrganizer` (the logged-in organizer's own profile).
- Roles are read from the **database row** on every request, not from the token. A role change or a disabled account takes effect on the next request.
- **Admin:**
  - `POST /admin/organizers` gives a registered user a profile and the ORGANIZER role, in one transaction;
  - `PATCH /admin/users/{id}` with `{"isActive": false}` disables an account. An admin can't disable themselves.
- **Organizer:** `GET` / `PATCH /organizer/profile`, with no id in the URL, so nobody can edit another organizer's profile.
- `scripts/create_admin.py`:
  - the only way to create an admin;
  - asks for the password twice, hidden; it isn't a command-line argument.

**Password hashing off the event loop**
- `hash_password` / `verify_password` are `async`: `asyncio.to_thread`, behind an **`asyncio.Semaphore(2)`** (`PASSWORD_HASH_CONCURRENCY`).
- There is no sync version to call by mistake.

**Demo data**
- `seed_demo_data` now also creates demo logins (password = `DEMO_USER_PASSWORD`), even when the events already exist:
  - `attendee@evently.app`;
  - one ORGANIZER login per demo organizer (`mobile-craft@evently.app`, ...).

**Lab:** `/lab/hash-blocking` (Argon2 on the loop) and `/lab/hash-to-thread` (the real `hash_password`).

**Tests:** 53 (26 new). They include two things SpendWise's `TestClient` couldn't test:
- two refreshes at **the same moment** (Phase 3 found that this test didn't actually prove the lock, and fixed it: see PHASE_3_SUMMARY.md);
- two registrations of one email at the same moment.

## The Measurements

**One hash:** ~25–40 ms of CPU. Argon2id with time cost 3, 64 MB of memory, 4 lanes.

**Does argon2 release the GIL?**
- While 4 threads hashed, a pure-Python loop on the main thread kept **73%** of its speed.
- Next to one pure-Python thread it kept only 50%.
- So yes: hashing threads don't hold the GIL. The remaining 27% is CPU and memory contention.

**100 hash requests at once** (`python -m scripts.lab_load_test --only hash-blocking hash-to-thread`):

| Endpoint | Total | `/health` during the burst |
| --- | --- | --- |
| `hash-blocking` (on the loop) | 2.23–2.36 s | **2.13–2.25 s**: the loop is frozen, as with `time.sleep` |
| `hash-to-thread`, first version (15 threads, no limit) | 1.37–1.59 s | **0.01–1.26 s**: varied from run to run |
| `hash-to-thread` + `Semaphore(2)` (final) | 1.56–1.58 s | **0.00 s**, 5 runs out of 5 |

Why the first version varied:
- Each hash uses 4 lanes, so 15 threads hashing at once means ~60 busy threads on 11 cores.
- The loop wasn't blocked, but its thread got too little CPU.
- Capping hashing at 2 at a time leaves CPU for the loop.
- The total hardly changed: the CPU was the limit either way.

**Lesson:** `to_thread` keeps the loop *free*; it doesn't create CPU. CPU-heavy work also needs a **limit**.

## Backend Concepts Demonstrated

- Authentication (401) vs authorization (403); roles checked on the server, never by hiding app buttons
- Role checks against the database row vs a role claim in the JWT (the immediate demotion trade-off)
- Mass assignment and `extra="forbid"`
- Bootstrapping the first admin with a server-side script
- CPU-bound work in async code: `to_thread`, the GIL, and limiting with a `Semaphore`
- Row locks proven with truly concurrent requests (`asyncio.gather`)
- UNIQUE constraints as the real guard against duplicate registrations
- A nullable foreign key as a deliberate model choice (vs SpendWise's backfill)

## Data Flow

```text
POST /api/v1/admin/organizers  {"userEmail": "sara@example.com", "name": "Sara's Workshops"}
  get_db()                 -> one AsyncSession for the request (shared by every dependency below)
  oauth2_scheme            -> the bearer token
  get_current_user         -> decode JWT (µs, on the loop) -> await SELECT user   401 / 403 disabled
  require_role(ADMIN)      -> user.role == ADMIN?                                403
  AdminService.create_organizer
     await SELECT user by email          404
     await SELECT organizer by user_id   409 already an organizer
     await SELECT organizer by name      409 name taken
     INSERT organizer + UPDATE users.role = ORGANIZER  -> await commit (one transaction)

POST /api/v1/auth/login  (100 at once)
  await SELECT user
  await verify_password -> async with Semaphore(2) -> await to_thread(argon2.verify)
     2 hash in threads; 98 wait as suspended coroutines; the loop serves /health meanwhile
```

## Important Files

- `app/core/security.py`: async hashing, the semaphore, and why the role isn't in the JWT
- `app/api/deps.py`: `get_current_user`, `require_role`, `CurrentOrganizer`
- `app/services/auth_service.py`, `admin_service.py`, `organizer_profile_service.py`
- `app/models/user.py`, `organizer.py` (why `user_id` is nullable), `refresh_token.py`
- `app/api/routes/auth.py`, `admin.py`, `organizer.py`
- `scripts/create_admin.py`, `scripts/seed_demo_data.py`
- `tests/test_auth.py`, `test_refresh_tokens.py` (the concurrent refresh), `test_roles.py` (the role matrix)

## API Added

| Method | Path | Who | Result |
| --- | --- | --- | --- |
| POST | `/api/v1/auth/register` | anyone | 201 attendee · 409 email taken · 422 (`role` sent) |
| POST | `/api/v1/auth/login` | anyone | tokens · 401 |
| POST | `/api/v1/auth/refresh` | anyone with a refresh token | new tokens · 401 · 403 disabled |
| POST | `/api/v1/auth/logout` | anyone | 204 |
| GET / PATCH | `/api/v1/auth/me` | logged in | the user, with `role` |
| POST | `/api/v1/admin/organizers` | ADMIN | 201 profile · 404 · 409 · 422 (an admin) |
| PATCH | `/api/v1/admin/users/{id}` | ADMIN | `{"isActive": bool}` · 404 · 422 (yourself) |
| GET / PATCH | `/api/v1/organizer/profile` | ORGANIZER | own profile · 409 name taken |

## Problems Found and Fixed During This Phase

1. **`to_thread` alone left `/health` slow under a login burst** (up to 1.26 s). Measured, explained by CPU contention (the GIL test ruled out the GIL), and fixed with a semaphore: 0.00 s.
2. **A flaky test.**
   - `test_filters` failed 1 run in 4. Two test events started in the same second, and same-second events are ordered by their random UUID.
   - The API was right (the order is stable for paging); the test expected creation order. Fixed by giving them different start times. 5 clean runs.
3. **A zsh trap.** `for c in "upgrade head" ...; do alembic $c` failed: zsh doesn't split `$c` into words the way bash does, so Alembic received one argument, "upgrade head". (Like SpendWise's `path` trap.)
4. **The migration's enum** needed the hand-added `DROP TYPE user_role` again.
5. **The first commit message** of Phase 1 had no blank line after the subject, so git showed the whole message as the title. Amended (local only).

## Interview Notes

- *"401 or 403?"*
  - 401 = we don't know who you are (log in).
  - 403 = we know, and you're not allowed (logging in again won't help).
- *"Put the role in the JWT?"*
  - It saves a database lookup, but a demotion or ban only takes effect when the token expires.
  - Here the user row is loaded anyway, so the role comes from the database.
  - With roles in tokens: keep access tokens short-lived, and keep a revocation list.
- *"How do you stop users from making themselves admin?"*
  - Never copy request fields onto the model.
  - Reject unknown fields.
  - Set the role on the server.
  - Create the first admin out-of-band.
- *"Password hashing in an async server?"*
  - It's CPU work, so run it in a thread: Argon2's C code releases the GIL.
  - Limit how many run at once, or the CPU-starved event loop slows down every request.
- *"How do you test a race condition?"* Fire the requests truly concurrently (`asyncio.gather` with separate DB sessions) and assert the invariant: one 200 and one 401, never two 200s.

## Learning Checklist

- [ ] Register through Swagger with `"role": "ADMIN"` in the body and read the 422
- [ ] Run `python -m scripts.create_admin --email you@example.com --name You`, log in as that admin, and make `attendee@evently.app` an organizer
- [ ] Run `python -m scripts.lab_load_test --only hash-blocking hash-to-thread` and explain the health column
- [ ] Set `PASSWORD_HASH_CONCURRENCY=15`, restart, run it again, and compare
- [ ] Explain why `test_two_refreshes_at_the_same_moment` ends with the winner's token dead too
- [ ] Explain why `organizers.user_id` is nullable here, while SpendWise's `user_id` columns weren't

## Future Improvements

- **Phase 3:** organizers create, edit, publish and cancel their events (`/organizer/events`), with the state machine and ownership checks
- Rate-limit login and refresh (Phase 7)
- A refresh "grace period" (a few seconds in which the just-rotated token still works) would make the parallel-refresh race harmless without app-side locking
- Email verification and password reset
