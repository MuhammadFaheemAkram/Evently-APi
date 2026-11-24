"""
Fill the database with demo organizers and events, the same ones as the
Android app's fake API (core/network/fake/FakeEventData.kt), so the app looks
the same when it switches to this API in Phase 8.

Run from the project root (virtual env active):
    python -m scripts.seed_demo_data            # only if the database is empty
    python -m scripts.seed_demo_data --reset    # delete all events/organizers first

PHASE 2: it also creates DEMO LOGINS (password = DEMO_USER_PASSWORD in .env),
even when the events already exist:
    attendee@evently.app        role ATTENDEE
    mobile-craft@evently.app    role ORGANIZER, manages "Mobile Craft Guild"
    design-loop@evently.app     ... one per demo organizer
(Admins are NOT seeded: create one on purpose with scripts/create_admin.py.)

Dates are relative to NOW (like the app's baseTimeMillis), so the events
are always "upcoming" whenever you seed. Plus two that the public must NOT
see: a draft and an event that already happened.

ASYNC SCRIPT: a script has no server to run its coroutines, so
asyncio.run(main()) starts an event loop, runs main() to the end, and
closes the loop. (Kotlin: runBlocking { main() } in a command-line program.)
"""

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, func, select

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.core.security import hash_password
from app.models import (
    Event,
    EventCategory,
    EventStatus,
    LocationType,
    Organizer,
    ScheduleSession,
    TicketKind,
    TicketType,
    User,
    UserRole,
)

ORGANIZERS = [
    ("Mobile Craft Guild", "A community for practical Android, Kotlin, and product engineering.", "mobile-craft"),
    ("Design Loop", "Workshops and talks for product designers and design systems teams.", "design-loop"),
    ("Civic Makers Collective", "Local gatherings for community, education, and public health.", "civic-makers"),
    ("Sound Yard", "Live music events and artist showcases in neighborhood venues.", "sound-yard"),
]

# (title, description, category, organizer index, days from now, hours long,
#  location type, venue, address, city, meeting url, featured,
#  ticket types: [(kind, price, capacity, sold)])
EVENTS = [
    ("Android Builders Connect",
     "A practical evening for Kotlin, Compose, architecture, and shipping reliable Android products.",
     EventCategory.TECHNOLOGY, 0, 2, 3, LocationType.OFFLINE, "Innovation Hub", "88 Market Street", "San Francisco", None, True,
     [(TicketKind.FREE, "0.00", 200, 150)]),
    ("Design Systems Summit",
     "A focused workshop on scalable components, governance, accessibility, and designer-developer workflow.",
     EventCategory.DESIGN, 1, 4, 5, LocationType.OFFLINE, "Downtown Studio", "24 Mission Avenue", "San Francisco", None, True,
     [(TicketKind.STANDARD, "49.00", 120, 80), (TicketKind.VIP, "149.00", 20, 16)]),
    ("Founder Breakfast Forum",
     "Early-stage operators discuss hiring, product signals, and customer development over breakfast.",
     EventCategory.BUSINESS, 0, 5, 2, LocationType.OFFLINE, "City Market Hall", "110 Ferry Plaza", "San Francisco", None, False,
     [(TicketKind.STANDARD, "25.00", 80, 64)]),
    ("Community Health Fair",
     "Free health screenings, wellness sessions, and local resource booths for families.",
     EventCategory.HEALTH, 2, 6, 6, LocationType.OFFLINE, "Civic Hall", "200 Grove Street", "San Francisco", None, False,
     [(TicketKind.FREE, "0.00", 500, 340)]),
    ("Compose Performance Clinic",
     "An online clinic for profiling recomposition, state reads, lazy lists, and animation performance.",
     EventCategory.TECHNOLOGY, 0, 8, 2, LocationType.ONLINE, "Online", None, None, "https://example.com/live/compose-clinic", True,
     [(TicketKind.FREE, "0.00", 300, 220), (TicketKind.WORKSHOP_PASS, "19.00", 30, 30)]),
    ("Live Music in the Park",
     "A relaxed evening showcase with local bands, food stalls, and family activities.",
     EventCategory.MUSIC, 3, 10, 4, LocationType.OFFLINE, "Riverside Lawn", "7 River Road", "Oakland", None, False,
     [(TicketKind.FREE, "0.00", 800, 510)]),
    ("Learning Habits Workshop",
     "A hands-on education workshop about building sustainable study systems and peer accountability.",
     EventCategory.EDUCATION, 2, 12, 3, LocationType.HYBRID, "Library Lab", "1 Civic Center Plaza", "San Francisco",
     "https://example.com/live/learning-habits", False,
     [(TicketKind.FREE, "0.00", 100, 82)]),
    ("Urban 5K Run Club",
     "A friendly morning run with pacing groups, hydration stops, and post-run stretching.",
     EventCategory.SPORTS, 2, 14, 2, LocationType.OFFLINE, "Bay Trail Start", "Pier 3", "San Francisco", None, False,
     [(TicketKind.FREE, "0.00", 150, 128)]),
]

SESSION_SPEAKERS = ["Maya Chen", "Jordan Lee"]


def make_event(row: tuple, organizers: list[Organizer], now: datetime) -> Event:
    (title, description, category, organizer_index, days, hours, location_type,
     venue, address, city, meeting_url, featured, tickets) = row
    # Whole hours, 18:00 UTC, so times look like real event times.
    starts_at = (now + timedelta(days=days)).replace(hour=18, minute=0, second=0, microsecond=0)
    event = Event(
        organizer=organizers[organizer_index],
        organizer_name=organizers[organizer_index].name,  # Phase 4: the search copy
        title=title,
        description=description,
        category=category,
        status=EventStatus.PUBLISHED,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(hours=hours),
        location_type=location_type,
        venue_name=venue,
        address=address,
        city=city,
        meeting_url=meeting_url,
        banner_url=f"https://example.com/events/{title.lower().replace(' ', '-')}.jpg",
        is_featured=featured,
        published_at=now,
    )
    for kind, price, capacity, sold in tickets:
        event.ticket_types.append(
            TicketType(kind=kind, price=Decimal(price), currency="USD", capacity=capacity, sold=sold)
        )
    # The same 3-part agenda as the app's fake data.
    event.sessions.append(
        ScheduleSession(title="Welcome and check-in", speaker_name=organizers[organizer_index].name,
                        starts_at=starts_at, ends_at=starts_at + timedelta(minutes=30))
    )
    event.sessions.append(
        ScheduleSession(title=f"{category.value.title()} trends in practice", speaker_name=SESSION_SPEAKERS[0],
                        starts_at=starts_at + timedelta(minutes=45), ends_at=starts_at + timedelta(minutes=105))
    )
    event.sessions.append(
        ScheduleSession(title="Community Q&A and next steps", speaker_name=SESSION_SPEAKERS[1],
                        starts_at=starts_at + timedelta(minutes=120), ends_at=starts_at + timedelta(minutes=165))
    )
    return event


async def ensure_demo_logins(db) -> None:
    """
    Create the demo users that don't exist yet, and link each demo organizer
    to its login. Safe to run again: existing users are left alone.
    """
    if not settings.demo_user_password:
        print("DEMO_USER_PASSWORD is not set in .env: no demo logins created.")
        return

    # ONE hash for every demo user (~40 ms in a thread) instead of one each.
    # Argon2 salts every hash, so equal passwords normally give different
    # hashes; sharing one is acceptable ONLY because these are throwaway demo accounts.
    password_hash = await hash_password(settings.demo_user_password)

    created = []
    if await db.scalar(select(User).where(User.email == "attendee@evently.app")) is None:
        db.add(User(email="attendee@evently.app", full_name="Alex Morgan", hashed_password=password_hash))
        created.append("attendee@evently.app")

    for name, _bio, slug in ORGANIZERS:
        organizer = await db.scalar(select(Organizer).where(Organizer.name == name))
        email = f"{slug}@evently.app"
        if organizer is None or organizer.user_id is not None:
            continue
        if await db.scalar(select(User).where(User.email == email)) is not None:
            continue
        user = User(email=email, full_name=name, hashed_password=password_hash, role=UserRole.ORGANIZER)
        db.add(user)
        await db.flush()  # INSERT now, so user.id exists for the link below
        organizer.user_id = user.id
        created.append(email)

    await db.commit()
    if created:
        print("Demo logins created (password = DEMO_USER_PASSWORD): " + ", ".join(created))
    else:
        print("Demo logins already exist.")


async def main(reset: bool) -> None:
    async with SessionLocal() as db:
        if reset:
            # Children are removed by ON DELETE CASCADE.
            await db.execute(delete(Event))
            await db.execute(delete(Organizer))
            await db.commit()
            print("Deleted all events and organizers.")

        existing = await db.scalar(select(func.count(Organizer.id)))
        if existing:
            print(f"The database already has {existing} organizers. Use --reset to start again.")
            await ensure_demo_logins(db)
            await engine.dispose()
            return

        now = datetime.now(UTC)
        organizers = []
        for name, bio, slug in ORGANIZERS:
            organizers.append(Organizer(name=name, bio=bio, avatar_url=f"https://example.com/organizers/{slug}.png"))

        events = []
        for row in EVENTS:
            events.append(make_event(row, organizers, now))

        # Two events the public endpoints must NOT return:
        draft = make_event(EVENTS[0], organizers, now)
        draft.title = "Kotlin Multiplatform Night (draft)"
        draft.status = EventStatus.DRAFT
        draft.published_at = None
        past = make_event(EVENTS[2], organizers, now - timedelta(days=30))
        past.title = "Founder Breakfast Forum (last month)"
        events.extend([draft, past])

        # add_all() only remembers the objects (no database work, no await).
        # commit() sends every INSERT, so it's the call that waits.
        db.add_all(organizers + events)
        await db.commit()
        print(f"Seeded {len(organizers)} organizers and {len(events)} events "
              f"({len(EVENTS)} published and upcoming, 1 draft, 1 past).")

        await ensure_demo_logins(db)

    # Close the pool's connections before the event loop closes.
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main(reset="--reset" in sys.argv))
