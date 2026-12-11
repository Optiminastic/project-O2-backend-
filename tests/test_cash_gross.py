from decimal import Decimal

from app.models import CashEntry, CashEntryLine
from app.services.cash_rules import gross_from_received
from app.services.locks import lock_projects, projects_of_codes
from app.services.numbering import business_date
from tests.conftest import auth_header
from tests.settlement_fixtures import cash_agent, code_for, participating_vendor, release_payout, run_while_locked


def _receipt_body(db, vendor, code, agent, amount):
    return {"direction": "IN", "entry_date": str(business_date()), "amount": amount, "assignment_ids": [code],
            "cash_agent_id": agent.id, "vendor_id": vendor.id}


def test_gross_matches_the_flowchart():
    assert gross_from_received(Decimal("113.00577552"), Decimal("0.2")) == Decimal("113.232240")


def test_a_participating_receipt_stores_gross(client, users, db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    release_payout(db, v, code, 114.84)
    res = client.post("/api/cash", json=_receipt_body(db, v, code, cash_agent(db, rate=0.2), 113.01),
                      headers=auth_header(users["exec"]))
    assert res.status_code == 201, res.text
    assert db.get(CashEntry, res.json()["id"]).gross_amount == Decimal("113.236473")


def test_gross_above_what_the_vendor_was_paid_is_refused(client, users, db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    release_payout(db, v, code, 114.84)
    res = client.post("/api/cash", json=_receipt_body(db, v, code, cash_agent(db, rate=0.2), 114.70),
                      headers=auth_header(users["manager"]))
    assert res.status_code == 400
    assert "paid ₹114.84" in res.json()["detail"]


def test_no_payout_means_no_cash_receipt(client, users, db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    res = client.post("/api/cash", json=_receipt_body(db, v, code, cash_agent(db), 10),
                      headers=auth_header(users["manager"]))
    assert res.status_code == 400


def test_an_older_receipt_without_gross_blocks_its_code(client, users, db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    release_payout(db, v, code, 114.84)
    agent = cash_agent(db, rate=0.2)
    first = client.post("/api/cash", json=_receipt_body(db, v, code, agent, 50), headers=auth_header(users["manager"])).json()
    row = db.get(CashEntry, first["id"])
    row.gross_amount = None  # as recorded before gross existed
    db.commit()
    res = client.post("/api/cash", json=_receipt_body(db, v, code, agent, 10), headers=auth_header(users["manager"]))
    assert res.status_code == 400
    assert "older cash receipts without a gross amount" in res.json()["detail"]
    codes = client.get("/api/cash/codes", headers=auth_header(users["manager"])).json()
    assert next(c for c in codes if c["id"] == code)["needs_reconciliation"] is True


def test_concurrent_receipts_cannot_pass_the_cap(client, users, db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    release_payout(db, v, code, 114.84)
    agent = cash_agent(db, rate=0.2)
    (project_id,) = projects_of_codes(db, [code])

    def lock(holder):
        lock_projects(holder, [project_id])

    def request():
        return client.post("/api/cash", json=_receipt_body(db, v, code, agent, 100), headers=auth_header(users["manager"]))

    def meanwhile(holder):
        holder.add(CashEntry(direction="IN", entry_date=business_date(), amount=100.0, cash_agent_id=agent.id,
                             vendor_id=v.id, gross_amount=Decimal("100.200401"), commission_rate=0.2,
                             commission_amount=0.2, lines=[CashEntryLine(assignment_id=code, amount=100.0)]))

    res = run_while_locked(lock, request, meanwhile)
    assert res.status_code == 400  # 100.2 already handed over; another 100.2 passes 114.84


def test_codes_show_the_gross_already_handed_back_for_flow_vendors(client, users, db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    release_payout(db, v, code, 114.84)
    agent = cash_agent(db, rate=0.2)
    assert client.post("/api/cash", json=_receipt_body(db, v, code, agent, 50),
                       headers=auth_header(users["manager"])).status_code == 201
    row = next(c for c in client.get("/api/cash/codes", headers=auth_header(users["manager"])).json() if c["id"] == code)
    assert (row["paid_to_vendor"], row["gross_received"], row["cash_return_fee_rate"]) == (114.84, 50.1, 1.4)
