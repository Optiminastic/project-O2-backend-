from decimal import Decimal

from app.models import CashEntry, CashReceiptCorrection
from app.services.cash_rules import NOT_IN_FLOW
from app.services.numbering import business_date
from tests.conftest import auth_header
from tests.settlement_fixtures import cash_agent, code_for, participating_vendor, release_payout


def _older_receipt(client, users, db, client_row, amount=113.01):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    release_payout(db, v, code, 114.84)
    agent = cash_agent(db, rate=0.2)
    body = {"direction": "IN", "entry_date": str(business_date()), "amount": amount, "assignment_ids": [code],
            "cash_agent_id": agent.id, "vendor_id": v.id}
    entry = client.post("/api/cash", json=body, headers=auth_header(users["manager"])).json()
    row = db.get(CashEntry, entry["id"])
    row.gross_amount = None
    row.commission_amount = 0.23
    db.commit()
    return entry["id"], code, v, agent


def _correct(client, user, entry_id, gross, fee, reason="Agent slip shows 113.24"):
    return client.post(f"/api/cash/{entry_id}/correct",
                       json={"gross_amount": gross, "commission_amount": fee, "reason": reason}, headers=auth_header(user))


def test_correction_saves_values_and_an_immutable_record(client, users, db, client_row):
    entry_id, code, *_ = _older_receipt(client, users, db, client_row)
    res = _correct(client, users["manager"], entry_id, "113.24", "0.23")
    assert res.status_code == 200, res.text
    db.expire_all()
    row = db.get(CashEntry, entry_id)
    assert row.gross_amount == Decimal("113.24")
    record = db.query(CashReceiptCorrection).filter_by(cash_entry_id=entry_id).one()
    assert (record.old_gross_amount, record.new_gross_amount, record.old_commission_amount, record.new_commission_amount) == (
        None, Decimal("113.24"), Decimal("0.230000"), Decimal("0.23"))
    assert record.reason == "Agent slip shows 113.24"


def test_gross_must_equal_received_plus_fee(client, users, db, client_row):
    entry_id, *_ = _older_receipt(client, users, db, client_row)
    res = _correct(client, users["manager"], entry_id, "113.30", "0.20")
    assert res.status_code == 400
    assert res.json()["detail"] == "Gross must equal the cash received (₹113.01) plus the fee."


def test_correction_unblocks_the_code(client, users, db, client_row):
    entry_id, code, v, agent = _older_receipt(client, users, db, client_row, amount=50)
    _correct(client, users["manager"], entry_id, "50.10", "0.10")
    body = {"direction": "IN", "entry_date": str(business_date()), "amount": 10, "assignment_ids": [code],
            "cash_agent_id": agent.id, "vendor_id": v.id}
    assert client.post("/api/cash", json=body, headers=auth_header(users["manager"])).status_code == 201


def test_only_older_receipts_can_be_corrected(client, users, db, client_row):
    entry_id, *_ = _older_receipt(client, users, db, client_row)
    _correct(client, users["manager"], entry_id, "113.24", "0.23")
    again = _correct(client, users["manager"], entry_id, "113.24", "0.23")
    assert again.status_code == 400
    assert again.json()["detail"] == "Only an older receipt without a gross amount can be corrected. Void and replace it instead."


def test_finance_executive_cannot_correct(client, users, db, client_row):
    entry_id, *_ = _older_receipt(client, users, db, client_row)
    assert _correct(client, users["exec"], entry_id, "113.24", "0.23").status_code == 403


def test_a_voided_receipt_cannot_be_corrected(client, users, db, client_row):
    entry_id, *_ = _older_receipt(client, users, db, client_row)
    assert client.post(f"/api/cash/{entry_id}/void", json={"reason": "wrong"}, headers=auth_header(users["manager"])).status_code == 200
    res = _correct(client, users["manager"], entry_id, "113.24", "0.23")
    assert res.status_code == 400
    assert "already voided" in res.json()["detail"]


def test_a_receipt_from_a_vendor_outside_the_flow_cannot_be_corrected(client, users, db, client_row):
    entry_id, _code, v, _agent = _older_receipt(client, users, db, client_row)
    v = db.merge(v)
    v.bill_share_rate = None
    v.cash_return_fee_rate = None
    db.commit()
    res = _correct(client, users["manager"], entry_id, "113.24", "0.23")
    assert res.status_code == 400
    assert res.json()["detail"] == NOT_IN_FLOW
    db.expire_all()
    row = db.get(CashEntry, entry_id)
    assert row.gross_amount is None
    assert float(row.commission_amount) == 0.23
    assert db.query(CashReceiptCorrection).filter_by(cash_entry_id=entry_id).count() == 0


def test_correction_amounts_have_at_most_two_decimals(client, users, db, client_row):
    entry_id, *_ = _older_receipt(client, users, db, client_row)
    assert _correct(client, users["manager"], entry_id, "113.236473", "0.226473").status_code == 422
