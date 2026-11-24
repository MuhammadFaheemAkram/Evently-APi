"""
SettingsService (Phase 7): the logged-in user's server-side settings.

A SETTING THAT CHANGES DATA ALREADY QUEUED
Reminders are queued at booking time with the user's lead time ("60 minutes
before"). If the user then changes it to 15 minutes, the reminders ALREADY in
the outbox must move too, or the new setting only applies to future bookings,
which nobody would expect. One UPDATE re-times all of this user's PENDING
reminders, in the same transaction as the setting:

    UPDATE notifications SET due_at = events.starts_at - <new lead time>
    FROM events
    WHERE notifications.event_id = events.id AND user_id = me
      AND kind = 'EVENT_REMINDER' AND status = 'PENDING'

(A reminder whose new time is already past goes out on the worker's next
run, if the event hasn't started; the worker checks that.)
"""

from datetime import timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Event, Notification, NotificationKind, NotificationStatus, User
from app.schemas.settings import SettingsResponse, SettingsUpdate


class SettingsService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    def get(self) -> SettingsResponse:
        return SettingsResponse.model_validate(self.user)

    async def update(self, data: SettingsUpdate) -> SettingsResponse:
        changes = data.model_dump(exclude_unset=True)
        if changes.get("notifications_enabled") is not None:
            self.user.notifications_enabled = changes["notifications_enabled"]
        if "preferred_city" in changes:
            self.user.preferred_city = changes["preferred_city"]

        new_lead = changes.get("reminder_minutes_before")
        if new_lead is not None and new_lead != self.user.reminder_minutes_before:
            self.user.reminder_minutes_before = new_lead
            statement = (
                update(Notification)
                .where(
                    Notification.event_id == Event.id,
                    Notification.user_id == self.user.id,
                    Notification.kind == NotificationKind.EVENT_REMINDER,
                    Notification.status == NotificationStatus.PENDING,
                )
                .values(due_at=Event.starts_at - timedelta(minutes=new_lead))
                .execution_options(synchronize_session=False)
            )
            await self.db.execute(statement)

        await self.db.commit()
        return self.get()
