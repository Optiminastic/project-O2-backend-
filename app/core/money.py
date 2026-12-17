"""Exact money arithmetic for the cash settlement.

Existing O2 money columns are Float, stored to 2 decimals: read them with ``dec``, which goes
through ``str(round(value, 2))`` so no binary float error enters a calculation. Rates are read
with ``rate``, which keeps every digit. Round only for display, with ``display``.
"""

from decimal import ROUND_HALF_UP, Decimal
from enum import Enum

HUNDRED = Decimal(100)
TOLERANCE = Decimal("0.01")
_PAISA = Decimal("0.01")


def dec(value: float | int | str | Decimal | None) -> Decimal:
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(round(value, 2)))
    return Decimal(str(value))


def rate(value: float | int | str | Decimal | None) -> Decimal:
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def pct(amount: Decimal, percent: Decimal) -> Decimal:
    return amount * percent / HUNDRED


def to_rupee(value: Decimal) -> Decimal:
    """The nearest whole rupee, halves up: cash is recorded in whole rupees."""
    return value.quantize(Decimal(1), rounding=ROUND_HALF_UP)


def display(value: Decimal) -> Decimal:
    return value.quantize(_PAISA, rounding=ROUND_HALF_UP)


class StepStatus(str, Enum):
    MATCHED = "matched"
    SHORT = "short"
    OVER = "over"
    NOT_YET = "not_yet"
    NEEDS_RECONCILIATION = "needs_reconciliation"


def step_status(expected: Decimal | None, actual: Decimal | None) -> StepStatus:
    if actual is None or expected is None:
        return StepStatus.NOT_YET
    difference = actual - expected
    if abs(difference) <= TOLERANCE:
        return StepStatus.MATCHED
    return StepStatus.OVER if difference > 0 else StepStatus.SHORT
