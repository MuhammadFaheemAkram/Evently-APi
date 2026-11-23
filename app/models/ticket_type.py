"""
The `ticket_types` table: what an event sells (or gives away), and how many.

    event "Design Systems Summit"
      ├── STANDARD   49.00 USD   capacity 120   sold 80
      └── VIP       149.00 USD   capacity  20   sold 16

`sold` IS STORED, ON PURPOSE (an exception to SpendWise's rule)
---------------------------------------------------------------
SpendWise never stored derived values: balances were SUMs, calculated on
every read. `sold` could also be counted from the tickets table. We store it
anyway, because Phase 5 needs it to stop OVERSELLING when 100 people book
the last seats at the same second:

    UPDATE ticket_types SET sold = sold + 1
    WHERE id = :id AND sold < capacity      -- 0 rows updated = sold out

and the CHECK below is the database's last line of defence: even buggy code
can never make `sold` go above `capacity`.
"""

import uuid
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, Enum, ForeignKey, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import TicketKind

if TYPE_CHECKING:
    from app.models.event import Event


class TicketType(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "ticket_types"

    __table_args__ = (
        # One STANDARD, one VIP, ... per event.
        UniqueConstraint("event_id", "kind"),
        CheckConstraint("capacity > 0", name="capacity_positive"),
        CheckConstraint("sold >= 0 AND sold <= capacity", name="sold_within_capacity"),
        CheckConstraint("price >= 0", name="price_not_negative"),
        CheckConstraint("kind <> 'FREE' OR price = 0", name="free_costs_nothing"),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    kind: Mapped[TicketKind] = mapped_column(Enum(TicketKind, name="ticket_kind"))

    # Money as in SpendWise: NUMERIC -> Decimal -> a JSON string ("49.00").
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    currency: Mapped[str] = mapped_column(String(3), default="USD")

    capacity: Mapped[int] = mapped_column(Integer)
    sold: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    event: Mapped["Event"] = relationship(back_populates="ticket_types", lazy="raise")

    @property
    def seats_left(self) -> int:
        """Plain Python on already-loaded columns: no database access, safe in async."""
        return self.capacity - self.sold
