"""
Building blocks shared by all schemas (carried over from SpendWise).

Schemas are the SAME in sync and async code: Pydantic validates and converts
data in memory, which never waits for anything.
"""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    """
    snake_case in Python (`starts_at`), camelCase in JSON (`startsAt`), the
    same keys the Android DTOs use. Converted automatically in both directions.

      from_attributes=True  -> can be built straight from a SQLAlchemy object
      populate_by_name=True -> snake_case input also accepted (handy in tests)
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


# A price: at most 2 decimals, at most 10 digits (matches NUMERIC(10, 2)).
# Sent as a JSON STRING ("49.00"), never a float, so the phone keeps it exact.
Money = Annotated[Decimal, Field(max_digits=10, decimal_places=2)]
