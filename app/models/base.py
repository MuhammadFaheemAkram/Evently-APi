"""
Shared building blocks for every database model.

Carried over from SpendWise unchanged: models are the SAME in sync and async
SQLAlchemy. Only HOW you load and save them changes (await, no lazy loading).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, MetaData, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Predictable constraint names (uq_categories_name_type, fk_..., ck_...) make
# later migrations ("drop constraint X") easy. Without this, PostgreSQL invents names.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Parent of all models. Alembic reads Base.metadata to generate migrations."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UUIDPrimaryKeyMixin:
    """
    `id` column holding a random UUID, e.g. 3f2b8c1e-6d4a-4f0e-9a51-0c2d7b1e8a90.

    Why UUIDs instead of auto-increment integers (1, 2, 3)?
      - IDs can't be guessed or counted (/accounts/2 tells nobody how many exist).
      - The CLIENT can create an ID before talking to the server, which makes
        safe retries possible (Phase 5: idempotent RSVPs).
      - Rows from different databases can be merged without ID clashes.
    PostgreSQL has a native UUID type (16 bytes), so it stays compact.
    """

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)


class TimestampMixin:
    """
    created_at / updated_at, filled by PostgreSQL itself.
    DateTime(timezone=True) = TIMESTAMPTZ: stored in UTC, never ambiguous.
    """

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
