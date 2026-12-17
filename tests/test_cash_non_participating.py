"""Vendors outside the cash settlement flow keep today's cash behaviour exactly."""

from app.models import CashEntry
from app.services.numbering import business_date
from tests.conftest import auth_header
from tests.settlement_fixtures import cash_agent, code_for, plain_vendor


def _receipt(db, vendor, code, agent, amount):
    return {"direction": "IN", "entry_date": str(business_date()), "amount": amount, "assignment_ids": [code],
            "cash_agent_id": agent.id, "vendor_id": vendor.id}


def test_agent_commission_is_added_on_top_of_the_cash_received(client, users, db, client_row):
    # The user's example: 114.37 received through a 0.2% agent is 114.37 / 99.8 x 100 = 114.60 from the vendor.
    v = plain_vendor(db)
    code = code_for(v, client_row, agreed_cost=10_000)
    res = client.post("/api/cash", json=_receipt(db, v, code, cash_agent(db, rate=0.2), 114.37),
                      headers=auth_header(users["manager"]))
    assert res.status_code == 201, res.text
    row = db.get(CashEntry, res.json()["id"])
    assert round(float(row.gross_amount), 2) == 114.60
    assert row.commission_amount == 0.23


def test_no_vendor_payout_needed(client, users, db, client_row):
    v = plain_vendor(db)
    code = code_for(v, client_row, agreed_cost=10_000)
    res = client.post("/api/cash", json=_receipt(db, v, code, cash_agent(db), 500), headers=auth_header(users["manager"]))
    assert res.status_code == 201


def test_cap_is_the_agreed_cost_with_the_agent_commission_added(client, users, db, client_row):
    v = plain_vendor(db)
    code = code_for(v, client_row, agreed_cost=1000)
    agent = cash_agent(db)  # 0.2%
    # 1,000 received is 1,002.00 with the commission: past the 1,000 amount.
    assert client.post("/api/cash", json=_receipt(db, v, code, agent, 1000), headers=auth_header(users["manager"])).status_code == 400
    assert client.post("/api/cash", json=_receipt(db, v, code, agent, 998), headers=auth_header(users["manager"])).status_code == 201
    over = client.post("/api/cash", json=_receipt(db, v, code, agent, 1), headers=auth_header(users["manager"]))
    assert over.status_code == 400


def test_older_receipts_without_gross_block_nothing(client, users, db, client_row):
    v = plain_vendor(db)
    code = code_for(v, client_row, agreed_cost=10_000)
    agent = cash_agent(db)
    client.post("/api/cash", json=_receipt(db, v, code, agent, 100), headers=auth_header(users["manager"]))
    res = client.post("/api/cash", json=_receipt(db, v, code, agent, 100), headers=auth_header(users["manager"]))
    assert res.status_code == 201
    codes = client.get("/api/cash/codes", headers=auth_header(users["manager"])).json()
    assert next(c for c in codes if c["id"] == code)["needs_reconciliation"] is False


def test_turning_the_flow_on_reports_receipts_that_will_need_correcting(client, users, db, client_row):
    v = plain_vendor(db)
    code = code_for(v, client_row, agreed_cost=10_000)
    # A receipt recorded before gross was stored needs correcting; a new one carries its gross already.
    db.add(CashEntry(direction="IN", entry_date=business_date(), amount=100, vendor_id=v.id))
    db.commit()
    client.post("/api/cash", json=_receipt(db, v, code, cash_agent(db), 100), headers=auth_header(users["manager"]))
    res = client.get(f"/api/vendors/{v.id}/cash-settlement-impact", headers=auth_header(users["manager"]))
    assert res.status_code == 200 and res.json() == {"older_receipts_to_correct": 1}
