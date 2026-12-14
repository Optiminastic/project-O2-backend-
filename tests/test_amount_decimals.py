"""Every rupee amount a user enters has at most 2 decimal places (paise)."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas.cash import CashEntryCreate, ReceiptCorrection
from app.schemas.handover import HandoverCreate
from tests.conftest import auth_header

THREE_DECIMALS = "100.005"
TWO_DECIMALS = "100.05"


def _cash_entry(amount):
    return CashEntryCreate(direction="IN", entry_date="2026-12-01", amount=amount, assignment_ids=[1], cash_agent_id=1)


def _handover(amount):
    return HandoverCreate(agent_id=1, amount=Decimal(amount), handover_date="2026-12-01", received_by="Ravi")


def _correction(gross, commission):
    return ReceiptCorrection(gross_amount=Decimal(gross), commission_amount=Decimal(commission), reason="Older receipt")


@pytest.mark.parametrize("build", [
    lambda a: _cash_entry(float(a)),
    _handover,
    lambda a: _correction(a, "1.00"),
    lambda a: _correction("100.00", a),
])
def test_more_than_two_decimals_is_refused(build):
    with pytest.raises(ValidationError):
        build(THREE_DECIMALS)


@pytest.mark.parametrize("build", [
    lambda a: _cash_entry(float(a)),
    _handover,
    lambda a: _correction(a, "1.00"),
    lambda a: _correction("100.00", a),
])
def test_two_decimals_is_accepted(build):
    build(TWO_DECIMALS)


def test_form_16a_tds_amount_has_at_most_two_decimals(client, users):
    res = client.post(
        "/api/taxation/client-tds-certificates",
        data={"client_id": 1, "financial_year": "2026-27", "quarter": 1, "certificate_number": "ABCDEFG",
              "certificate_date": "2026-07-15", "tds_amount": THREE_DECIMALS},
        files={"file": ("16a.pdf", b"%PDF-1.4", "application/pdf")},
        headers=auth_header(users["cfo"]),
    )
    assert res.status_code == 422
    assert any(err["loc"][-1] == "tds_amount" for err in res.json()["detail"])
