from datetime import timedelta

import pytest

from app.models import Agent, CashAgent, CashEntry, ClientInvoice, InvoiceStatus, Vendor
from app.models.cash import GROUP_CO_CASH_AGENT
from app.routers.cash import split_equally
from app.services.numbering import business_date
from tests.conftest import assignment_for, auth_header, default_service_id


def _vendor(db, n=0):
    v = Vendor(business_name=f"Cash Vendor {n}", email=f"v{n}@cash.example")
    db.add(v)
    db.commit()
    return v


def _codes(db, client_row, count=2, agreed_cost=1_000_000):
    """``count`` UPS codes, each for its own vendor."""
    return [assignment_for(_vendor(db, n).id, client_row.id, agreed_cost=agreed_cost) for n in range(count)]


def _cash_agent(db, active=True, rate=2.5, name="Rakesh"):
    a = CashAgent(name=name, phone="9810000000", commission_rate=rate, is_active=active)
    db.add(a)
    db.commit()
    return a


def _vendor_of(db, assignment_id):
    from app.models import ProjectVendorService

    return db.get(ProjectVendorService, assignment_id).project_vendor.vendor_id


def _receipt(db, codes, agent, amount=1000):
    return {"direction": "IN", "entry_date": str(business_date()), "amount": amount, "assignment_ids": codes,
            "cash_agent_id": agent.id, "vendor_id": _vendor_of(db, codes[0])}


def _outward(codes, agent, amount=500):
    return {"direction": "OUT", "entry_date": str(business_date()), "amount": amount, "assignment_ids": codes,
            "cash_agent_id": agent.id}


def test_split_is_equal_to_the_paisa():
    assert split_equally(100, 3) == [33.34, 33.33, 33.33]
    assert round(sum(split_equally(1000.01, 7)), 2) == 1000.01


# ---------- cash agents ----------


def test_group_co_cash_agent_is_built_in_at_zero_commission(client, users):
    rows = client.get("/api/cash/agents", headers=auth_header(users["exec"])).json()
    group = rows[0]
    assert (group["name"], group["commission_rate"], group["is_group_company"], group["is_active"]) == (GROUP_CO_CASH_AGENT, 0, True, True)


def test_managers_add_and_edit_cash_agents(client, users):
    h = auth_header(users["manager"])
    res = client.post("/api/cash/agents", json={"name": "Suresh", "phone": "98100 12345", "commission_rate": 1.4}, headers=h)
    assert res.status_code == 201, res.text
    agent = res.json()
    assert (agent["name"], agent["phone"], agent["commission_rate"], agent["is_group_company"]) == ("Suresh", "9810012345", 1.4, False)
    edited = client.patch(f"/api/cash/agents/{agent['id']}", json={"commission_rate": 2, "is_active": False}, headers=h).json()
    assert (edited["commission_rate"], edited["is_active"]) == (2, False)
    # Executives may record cash but not manage the agents.
    hx = auth_header(users["exec"])
    assert client.post("/api/cash/agents", json={"name": "X", "phone": "9810012345", "commission_rate": 1}, headers=hx).status_code == 403
    assert client.patch(f"/api/cash/agents/{agent['id']}", json={"name": "Y"}, headers=hx).status_code == 403


@pytest.mark.parametrize("body", [
    {"phone": "9810012345", "commission_rate": 1},
    {"name": "A", "commission_rate": 1},
    {"name": "A", "phone": "12", "commission_rate": 1},
    {"name": "A", "phone": "9810012345", "commission_rate": 101},
    {"name": "A", "phone": "9810012345"},
])
def test_cash_agent_needs_name_phone_and_commission(client, users, body):
    assert client.post("/api/cash/agents", json=body, headers=auth_header(users["manager"])).status_code == 422


def test_group_co_keeps_zero_commission_and_stays_active(client, users, db):
    group = db.query(CashAgent).filter(CashAgent.is_group_company.is_(True)).one()
    h = auth_header(users["cfo"])
    assert client.patch(f"/api/cash/agents/{group.id}", json={"commission_rate": 1}, headers=h).status_code == 400
    assert client.patch(f"/api/cash/agents/{group.id}", json={"is_active": False}, headers=h).status_code == 400
    assert client.patch(f"/api/cash/agents/{group.id}", json={"phone": "9810012345"}, headers=h).status_code == 200


# ---------- recording cash ----------


def test_cash_receipt_is_from_one_vendor_through_a_cash_agent(client, users, db, client_row):
    vendor = _vendor(db)
    codes = [assignment_for(vendor.id, client_row.id), assignment_for(vendor.id)]
    agent = _cash_agent(db)
    res = client.post("/api/cash", json=_receipt(db, codes, agent, 1001), headers=auth_header(users["exec"]))
    assert res.status_code == 201, res.text
    entry = res.json()
    # Whole rupees: the odd rupee goes to the first code.
    assert [l["amount"] for l in entry["lines"]] == [501, 500]
    # The agent's commission is on top of the cash, to the nearest rupee: 1,001 / 97.5 x 100 - 1,001 = 25.67.
    assert entry["commission_amount"] == 26
    assert (entry["agent_name"], entry["vendor_name"]) == ("Rakesh", "Cash Vendor 0")
    # The agent's commission as it was when recorded.
    assert entry["commission_rate"] == 2.5
    listed = client.get("/api/cash?direction=IN", headers=auth_header(users["exec"])).json()
    assert [e["id"] for e in listed] == [entry["id"]]


def test_cash_receipt_needs_the_vendor_and_only_its_codes(client, users, db, client_row):
    codes = _codes(db, client_row, 2)  # two vendors
    agent = _cash_agent(db)
    h = auth_header(users["exec"])
    body = _receipt(db, codes, agent)
    res = client.post("/api/cash", json=body, headers=h)
    assert res.status_code == 400 and "not Cash Vendor 0's UPS code" in res.json()["detail"]
    assert client.post("/api/cash", json={**body, "vendor_id": None}, headers=h).status_code == 400
    assert client.post("/api/cash", json={**body, "vendor_id": 999999}, headers=h).status_code == 404


def test_cash_outward_needs_an_active_cash_agent_and_no_vendor(client, users, db, client_row):
    codes = _codes(db, client_row, 1)
    h = auth_header(users["manager"])
    body = _outward(codes, _cash_agent(db))
    assert client.post("/api/cash", json={**body, "cash_agent_id": None}, headers=h).status_code == 422
    assert client.post("/api/cash", json={**body, "cash_agent_id": 999999}, headers=h).status_code == 404
    inactive = _cash_agent(db, active=False, name="Old")
    assert client.post("/api/cash", json={**body, "cash_agent_id": inactive.id}, headers=h).status_code == 400
    assert client.post("/api/cash", json={**body, "vendor_id": _vendor_of(db, codes[0])}, headers=h).status_code == 400
    res = client.post("/api/cash", json=body, headers=h)
    assert res.status_code == 201, res.text
    assert res.json()["agent_name"] == "Rakesh" and res.json()["vendor_name"] is None


def test_group_co_earns_no_commission(client, users, db, client_row):
    codes = _codes(db, client_row, 1)
    group = db.query(CashAgent).filter(CashAgent.is_group_company.is_(True)).one()
    res = client.post("/api/cash", json=_outward(codes, group, 800), headers=auth_header(users["exec"]))
    assert res.status_code == 201, res.text
    assert (res.json()["agent_name"], res.json()["commission_amount"]) == (GROUP_CO_CASH_AGENT, 0)


def test_cash_cannot_go_past_the_ups_amount_each_way(client, users, db, client_row):
    codes = _codes(db, client_row, 1, agreed_cost=1000)
    agent = _cash_agent(db)
    h = auth_header(users["exec"])
    # Receipts count with the agent's 2.5% on top: 585 received is 600.00 from the vendor.
    assert client.post("/api/cash", json=_receipt(db, codes, agent, 585), headers=h).status_code == 201
    over = client.post("/api/cash", json=_receipt(db, codes, agent, 391), headers=h)
    assert over.status_code == 400 and "₹400.00 left" in over.json()["detail"]
    assert client.post("/api/cash", json=_receipt(db, codes, agent, 390), headers=h).status_code == 201
    # Cash paid out has its own limit on the same code.
    assert client.post("/api/cash", json=_outward(codes, agent, 1000), headers=h).status_code == 201
    assert client.post("/api/cash", json=_outward(codes, agent, 1), headers=h).status_code == 400


def test_bad_entries_are_refused(client, users, db, client_row):
    codes = _codes(db, client_row, 1)
    h = auth_header(users["exec"])
    base = _receipt(db, codes, _cash_agent(db), 10)
    assert client.post("/api/cash", json={**base, "assignment_ids": []}, headers=h).status_code == 422
    assert client.post("/api/cash", json={**base, "assignment_ids": codes * 2}, headers=h).status_code == 422
    assert client.post("/api/cash", json={**base, "assignment_ids": [999999]}, headers=h).status_code == 404
    assert client.post("/api/cash", json={**base, "amount": 0}, headers=h).status_code == 422
    future = str(business_date() + timedelta(days=2))
    assert client.post("/api/cash", json={**base, "entry_date": future}, headers=h).status_code == 400
    # Coordinators cannot record cash.
    assert client.post("/api/cash", json=base, headers=auth_header(users["coordinator"])).status_code == 403


def test_only_admin_voids_an_entry(client, users, db, client_row):
    codes = _codes(db, client_row, 1)
    entry = client.post("/api/cash", json=_receipt(db, codes, _cash_agent(db), 10), headers=auth_header(users["exec"])).json()
    void = lambda user: client.post(f"/api/cash/{entry['id']}/void", json={"reason": "Entered twice"}, headers=auth_header(user))
    assert client.delete(f"/api/cash/{entry['id']}", headers=auth_header(users["manager"])).status_code == 405
    assert void(users["exec"]).status_code == 403
    assert void(users["manager"]).status_code == 403
    assert void(users["ceo"]).status_code == 200
    assert client.get("/api/cash", headers=auth_header(users["exec"])).json() == []


def test_older_entries_keep_their_referral_agent_name(client, users, db, client_row):
    agent = Agent(business_name="Rakesh Agencies", commission_rate=2, is_active=True)
    db.add(agent)
    db.commit()
    db.add(CashEntry(direction="OUT", entry_date=business_date(), amount=100, agent_id=agent.id))
    db.commit()
    rows = client.get("/api/cash?direction=OUT", headers=auth_header(users["exec"])).json()
    assert rows[0]["agent_name"] == "Rakesh Agencies" and rows[0]["cash_agent_id"] is None


def test_overview_is_month_by_month(client, users, db, client_row):
    codes = _codes(db, client_row, 1)
    today = business_date()
    for number, status, taxable in (("INV/C1", InvoiceStatus.SENT, 1000), ("INV/C2", InvoiceStatus.CANCELLED, 5000)):
        db.add(ClientInvoice(client_id=client_row.id, agent_id=client_row.agent_id, service_id=default_service_id(),
                             status=status, invoice_number=number, invoice_date=today, taxable_value=taxable,
                             gst_amount=taxable * 0.18, total_amount=taxable * 1.18))
    db.commit()
    h = auth_header(users["manager"])
    agent = _cash_agent(db)
    assert client.post("/api/cash", json=_receipt(db, codes, agent, 700), headers=h).status_code == 201
    assert client.post("/api/cash", json=_outward(codes, agent, 200), headers=h).status_code == 201
    rows = client.get("/api/cash/overview?months=3", headers=h).json()
    assert len(rows) == 3 and rows[-1]["month"] == today.strftime("%Y-%m")
    now = rows[-1]
    assert (now["invoice_taxable"], now["invoice_gst"], now["invoice_total"], now["invoice_count"]) == (1000, 180, 1180, 1)
    assert (now["cash_received"], now["cash_paid"]) == (700, 200)
    assert rows[0]["cash_received"] == 0


def test_ups_codes_are_listed_with_the_cash_they_carry(client, users, db, client_row):
    codes = _codes(db, client_row, 2, agreed_cost=5000)
    h = auth_header(users["exec"])
    client.post("/api/cash", json=_receipt(db, codes[:1], _cash_agent(db), 300), headers=h)
    rows = client.get("/api/cash/codes", headers=h).json()
    assert set(codes) <= {r["id"] for r in rows}
    assert all(r["code"] and r["project_code"] and r["vendor_id"] for r in rows)
    first = next(r for r in rows if r["id"] == codes[0])
    assert (first["agreed_cost"], first["cash_received"], first["cash_paid"]) == (5000, 300, 0)
    # One vendor's codes only.
    vendor_id = _vendor_of(db, codes[1])
    only = client.get(f"/api/cash/codes?vendor_id={vendor_id}", headers=h).json()
    assert [r["id"] for r in only] == [codes[1]]


def test_cash_is_recorded_to_the_nearest_rupee(client, users, db, client_row):
    codes = _codes(db, client_row, 1)
    h = auth_header(users["exec"])
    agent = _cash_agent(db)
    up = client.post("/api/cash", json=_receipt(db, codes, agent, 566.5), headers=h).json()
    down = client.post("/api/cash", json=_receipt(db, codes, agent, 23.49), headers=h).json()
    assert (up["amount"], down["amount"]) == (567, 23)
    assert client.post("/api/cash", json=_receipt(db, codes, agent, 0.49), headers=h).status_code == 400


def test_cash_paid_out_goes_to_an_agent_from_the_agents_page(client, users, db, client_row):
    codes = _codes(db, client_row, 1)
    h = auth_header(users["exec"])
    agent = Agent(business_name="Sharma Referrals", commission_rate=4, is_active=True)
    db.add(agent)
    db.commit()
    listed = client.get("/api/cash/payee-agents", headers=h).json()
    assert "Sharma Referrals" in [a["name"] for a in listed]
    body = {"direction": "OUT", "entry_date": str(business_date()), "amount": 500, "assignment_ids": codes, "agent_id": agent.id}
    res = client.post("/api/cash", json=body, headers=h)
    assert res.status_code == 201, res.text
    # Paid straight to the agent: no carrying commission.
    assert (res.json()["agent_name"], res.json()["agent_id"], res.json()["commission_amount"]) == ("Sharma Referrals", agent.id, 0)
    # Not both agents, and a receipt still needs its cash agent.
    assert client.post("/api/cash", json={**body, "cash_agent_id": _cash_agent(db).id}, headers=h).status_code == 422
    assert client.post("/api/cash", json={**_receipt(db, codes, _cash_agent(db, name="R2"), 10), "cash_agent_id": None},
                       headers=h).status_code == 422
