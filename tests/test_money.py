from decimal import Decimal

import pytest

from app.core.money import TOLERANCE, StepStatus, dec, display, pct, rate, step_status


def test_dec_reads_a_float_as_its_two_decimal_value():
    assert dec(114.84) == Decimal("114.84")
    assert dec(0.1 + 0.2) == Decimal("0.30")
    assert dec(None) == Decimal("0")
    assert dec(Decimal("1.60776")) == Decimal("1.60776")


def test_rate_keeps_every_digit_of_a_float_rate():
    assert rate(0.2) == Decimal("0.2")
    assert rate(0.125) == Decimal("0.125")


def test_flowchart_chain_in_decimal():
    paid = pct(Decimal("116"), Decimal("99"))
    assert paid == Decimal("114.84")
    keeps = pct(paid, Decimal("1.4"))
    assert keeps == Decimal("1.60776")
    handed = paid - keeps
    assert handed == Decimal("113.23224")
    fee = pct(handed, Decimal("0.2"))
    assert fee == Decimal("0.22646448")
    assert handed - fee == Decimal("113.00577552")
    assert display(handed - fee) == Decimal("113.01")


@pytest.mark.parametrize(
    ("expected", "actual", "status"),
    [
        ("114.84", "114.84", StepStatus.MATCHED),
        ("114.84", "114.85", StepStatus.MATCHED),
        ("114.84", "114.83", StepStatus.MATCHED),
        ("114.84", "114.851", StepStatus.OVER),
        ("114.84", "114.829", StepStatus.SHORT),
        ("114.84", "115.83", StepStatus.OVER),
    ],
)
def test_tolerance_is_one_paisa(expected, actual, status):
    assert TOLERANCE == Decimal("0.01")
    assert step_status(Decimal(expected), Decimal(actual)) == status


def test_no_actual_is_not_yet():
    assert step_status(Decimal("1"), None) == StepStatus.NOT_YET
