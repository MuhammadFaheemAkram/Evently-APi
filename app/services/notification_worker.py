"""
THE NOTIFICATION WORKER (Phase 6): reads the outbox and sends pushes.

One run (run_once) has four steps, and NO database connection is held while
pushes are in flight:

    1. CLAIM    short transaction: take up to 50 due rows (SKIP LOCKED + lease), COMMIT
    2. DECIDE   short read: load them with their event/ticket/user; is each still true?
                connection given back
    3. SEND     the FAN-OUT: all pushes concurrently, at most 20 in flight
                (TaskGroup + Semaphore), each with its own deadline (asyncio.timeout)
    4. RECORD   short transaction: SENT / retry later (backoff) / FAILED / SKIPPED, COMMIT

Why the fan-out matters (measured in docs/PHASE_6_SUMMARY.md): pushes take
~0.2 s each on someone else's servers. 200 of them one after another = 40 s.
With 20 in flight = 10 rounds of 0.2 s = ~2 s, on ONE thread, no extra
connections to PostgreSQL. This is the workload async exists for, and the
same shape as calling an LLM for 200 documents.

run_forever loops run_once until told to stop, and stops GRACEFULLY: a
batch that has started is finished and recorded first (see app/main.py).

Kotlin analogy: a coroutineScope { items.map { async { semaphore.withPermit {
withTimeout(5_000) { send(it) } } } } } inside a while (isActive) loop.
"""

import asyncio
import logging
import random
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.push import PushClient, PushError
from app.models import Event, EventStatus, Notification, NotificationKind, Ticket, TicketStatus, User
from app.repositories import NotificationRepository

logger = logging.getLogger(__name__)


@dataclass
class WorkerSettings:
    batch_size: int = 50
    concurrency: int = 20
    lease_seconds: float = 60
    max_attempts: int = 5
    retry_base_seconds: float = 2.0
    send_timeout_seconds: float = 5.0
    poll_seconds: float = 2.0


def worker_settings_from_config() -> WorkerSettings:
    """The WORKER's settings from the app's settings (.env)."""
    from app.core.config import settings

    return WorkerSettings(
        batch_size=settings.notification_batch_size,
        concurrency=settings.notification_concurrency,
        lease_seconds=settings.notification_lease_seconds,
        max_attempts=settings.notification_max_attempts,
        retry_base_seconds=settings.notification_retry_base_seconds,
        send_timeout_seconds=settings.push_timeout_seconds,
        poll_seconds=settings.notification_poll_seconds,
    )


@dataclass
class OutgoingPush:
    notification_id: uuid.UUID
    user_id: uuid.UUID
    attempts: int
    title: str
    body: str


@dataclass
class RunStats:
    claimed: int = 0
    sent: int = 0
    skipped: int = 0
    retried: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


def local_time(moment: datetime, time_zone: str) -> str:
    """'Thu 27 Nov, 18:00' in the USER's time zone: the phone shows what the user expects."""
    return moment.astimezone(ZoneInfo(time_zone)).strftime("%a %d %b, %H:%M")


def render(
    notification: Notification, event: Event, ticket: Ticket | None, user: User, now: datetime
) -> tuple[str, str] | str:
    """
    (title, body) to send, or a string = the reason to SKIP it.

    Checked NOW, not when the row was queued: the outbox row is an intention
    ("remind them"), and the world may have changed since (ticket cancelled,
    event cancelled, worker was down until after the start).
    """
    if not user.notifications_enabled:
        # Phase 7: the user turned pushes off (GET/PATCH /settings). Kept as
        # SKIPPED with the reason, so support can see why nothing arrived.
        return "The user has turned notifications off."

    ticket_active = ticket is not None and ticket.status != TicketStatus.CANCELLED
    when = local_time(event.starts_at, user.time_zone)

    if notification.kind == NotificationKind.RSVP_CONFIRMED:
        if not ticket_active:
            return "The ticket was cancelled before the confirmation went out."
        return f"You're going to {event.title}", f"{when}. Your ticket is in the Tickets tab."

    if notification.kind == NotificationKind.EVENT_REMINDER:
        if not ticket_active:
            return "The ticket was cancelled."
        if event.status != EventStatus.PUBLISHED:
            return "The event was cancelled."
        if event.starts_at <= now:
            return "Too late: the event has already started."
        place = event.venue_name or "Online"
        return f"Starting soon: {event.title}", f"{when} at {place}."

    # EVENT_CANCELLED: always worth telling.
    reason = event.cancellation_reason or "No reason given."
    return f"Cancelled: {event.title}", f"The event on {when} was cancelled. {reason}"


class NotificationWorker:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        push: PushClient,
        settings: WorkerSettings | None = None,
    ):
        self.session_factory = session_factory
        self.push = push
        self.settings = settings or WorkerSettings()

    # ------------------------------------------------------------ one run

    async def run_once(self) -> RunStats:
        stats = RunStats()

        # 1. CLAIM: its own short transaction, committed at once.
        async with self.session_factory() as db:
            lease = timedelta(seconds=self.settings.lease_seconds)
            ids = await NotificationRepository(db).claim_due(self.settings.batch_size, lease)
            await db.commit()
        stats.claimed = len(ids)
        if not ids:
            return stats

        # 2. DECIDE: read what we need, then give the connection back.
        now = datetime.now(UTC)
        outgoing: list[OutgoingPush] = []
        skipped: list[tuple[uuid.UUID, str]] = []
        async with self.session_factory() as db:
            rows = await NotificationRepository(db).load_claimed(ids)
        for notification, event, ticket, user in rows:
            rendered = render(notification, event, ticket, user, now)
            if isinstance(rendered, str):
                skipped.append((notification.id, rendered))
            else:
                title, body = rendered
                outgoing.append(OutgoingPush(notification.id, notification.user_id, notification.attempts, title, body))

        # 3. SEND: no transaction open, no connection held, all at once (with a limit).
        results = await self._send_all(outgoing)

        # 4. RECORD: one short transaction for the whole batch.
        sent_at = datetime.now(UTC)
        async with self.session_factory() as db:
            repository = NotificationRepository(db)
            for notification_id, reason in skipped:
                await repository.mark_skipped(notification_id, reason)
                stats.skipped += 1
            for push, error in results:
                if error is None:
                    await repository.mark_sent(push.notification_id, push.title, push.body, sent_at)
                    stats.sent += 1
                elif push.attempts >= self.settings.max_attempts:
                    await repository.mark_failed(push.notification_id, error)
                    stats.failed += 1
                    stats.errors.append(error)
                else:
                    await repository.mark_retry(push.notification_id, error, sent_at + self._backoff(push.attempts))
                    stats.retried += 1
                    stats.errors.append(error)
            await db.commit()

        logger.info(
            "Notifications: claimed %s, sent %s, retry %s, failed %s, skipped %s",
            stats.claimed, stats.sent, stats.retried, stats.failed, stats.skipped,
        )
        return stats

    def _backoff(self, attempts: int) -> timedelta:
        """
        EXPONENTIAL BACKOFF + JITTER: 2 s, 4 s, 8 s, 16 s ... after attempt 1, 2, 3, 4,
        plus up to one base interval of randomness. Exponential: a provider
        that's down gets fewer and fewer retries, not a flood. Jitter: 1,000
        messages that failed together don't all retry at the same instant.
        """
        base = self.settings.retry_base_seconds
        seconds = base * (2 ** (attempts - 1)) + random.uniform(0, base)
        return timedelta(seconds=seconds)

    async def _send_all(self, outgoing: list[OutgoingPush]) -> list[tuple[OutgoingPush, str | None]]:
        """
        FAN-OUT. A TaskGroup runs every send concurrently; a Semaphore keeps
        at most `concurrency` of them in flight (be polite to the provider,
        and stay inside the HTTP client's connection pool).

        Each send CATCHES its own errors and returns them as a value. In a
        TaskGroup, one task RAISING cancels all the others, which is right
        for "all or nothing" work, but wrong here: one failed push must not
        stop the other 199.
        """
        slots = asyncio.Semaphore(self.settings.concurrency)
        tasks = []
        async with asyncio.TaskGroup() as group:
            for push in outgoing:
                tasks.append(group.create_task(self._send_one(push, slots)))
        results = []
        for task in tasks:
            results.append(task.result())
        return results

    async def _send_one(self, push: OutgoingPush, slots: asyncio.Semaphore) -> tuple[OutgoingPush, str | None]:
        async with slots:
            try:
                # A deadline for the WHOLE call (httpx's timeout is per network step).
                async with asyncio.timeout(self.settings.send_timeout_seconds):
                    await self.push.send(push.notification_id, push.user_id, push.title, push.body)
                return push, None
            except PushError as error:
                return push, str(error)
            except TimeoutError:
                return push, f"No answer within {self.settings.send_timeout_seconds} s"

    # ------------------------------------------------------------ forever

    async def run_forever(self, stop: asyncio.Event) -> None:
        """
        Run batches until `stop` is set. After a FULL batch, go again at once
        (there's probably more waiting); otherwise sleep `poll_seconds`, but
        wake up early if stop is set (asyncio.wait_for on the event).

        A crash in one run is logged, not fatal: the next run tries again,
        and claimed rows come back when their lease expires.
        """
        logger.info("Notification worker started.")
        while not stop.is_set():
            try:
                stats = await self.run_once()
            except Exception:
                logger.exception("Notification worker run failed; trying again shortly.")
                stats = RunStats()
            if stats.claimed >= self.settings.batch_size:
                continue
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.settings.poll_seconds)
            except TimeoutError:
                pass  # no stop signal: time for the next poll
        logger.info("Notification worker stopped.")
