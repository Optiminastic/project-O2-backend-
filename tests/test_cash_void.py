from app.models import CashEntry
from app.services.numbering import business_date
from tests.conftest import auth_header
from tests.settlement_fixtures import cash_agent, code_for, plain_vendor


def _receipt(client, user, db, client_row, amount=500, replaces=None):
    v = plain_vendor(db, n=amount)
    code = code_for(v, client_row, agreed_cost=10_000)
    body = {"direction": "IN", "entry_date": str(business_date()), "amount": amount, "assignment_ids": [code],
            "cash_agent_id": cash_agent(db, name=f"C{amount}").id, "vendor_id": v.id}
    if replaces:
        body["replaces_entry_id"] = replaces
    return client.post("/api/cash", json=body, headers=auth_header(user))


def _void(client, user, entry_id, reason="Entered twice"):
    return client.post(f"/api/cash/{entry_id}/void", json={"reason": reason}, headers=auth_header(user))


def test_delete_is_refused(client, users, db, client_row):
    entry = _receipt(client, users["manager"], db, client_row).json()
    res = client.delete(f"/api/cash/{entry['id']}", headers=auth_header(users["ceo"]))
    assert res.status_code == 405
    assert res.json()["detail"] == "Cash entries cannot be deleted. Void it with a reason."


def test_void_keeps_the_record_and_drops_it_from_totals(client, users, db, client_row):
    entry = _receipt(client, users["manager"], db, client_row, amount=500).json()
    res = _void(client, users["ceo"], entry["id"])
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["void_reason"] == "Entered twice" and body["voided_by_name"] and body["amount"] == 500
    active = client.get("/api/cash", headers=auth_header(users["manager"])).json()
    voided = client.get("/api/cash?voided=true", headers=auth_header(users["manager"])).json()
    assert entry["id"] not in [e["id"] for e in active]
    assert entry["id"] in [e["id"] for e in voided]
    assert db.get(CashEntry, entry["id"]) is not None


def test_void_needs_a_reason_and_happens_once(client, users, db, client_row):
    entry = _receipt(client, users["manager"], db, client_row).json()
    assert _void(client, users["ceo"], entry["id"], reason=" ").status_code == 422
    assert _void(client, users["ceo"], entry["id"]).status_code == 200
    again = _void(client, users["ceo"], entry["id"])
    assert again.status_code == 400 and again.json()["detail"] == "This cash entry is already voided."


def test_finance_executive_cannot_void(client, users, db, client_row):
    entry = _receipt(client, users["exec"], db, client_row).json()
    assert _void(client, users["exec"], entry["id"]).status_code == 403


def test_only_admin_can_void(client, users, db, client_row):
    entry = _receipt(client, users["manager"], db, client_row).json()
    for role in ("manager", "cfo", "coordinator"):
        assert _void(client, users[role], entry["id"]).status_code == 403
    assert _void(client, users["ceo"], entry["id"]).status_code == 200


def test_payouts_are_void_only_too(client, users, db, client_row):
    v = plain_vendor(db, n=9)
    code = code_for(v, client_row, agreed_cost=10_000)
    body = {"direction": "OUT", "entry_date": str(business_date()), "amount": 300, "assignment_ids": [code],
            "cash_agent_id": cash_agent(db, name="Out").id}
    entry = client.post("/api/cash", json=body, headers=auth_header(users["manager"])).json()
    assert client.delete(f"/api/cash/{entry['id']}", headers=auth_header(users["ceo"])).status_code == 405
    assert _void(client, users["ceo"], entry["id"]).status_code == 200


def test_a_voided_payout_frees_the_agreed_cost_cap(client, users, db, client_row):
    v = plain_vendor(db, n=10)
    code = code_for(v, client_row, agreed_cost=1000)
    agent = cash_agent(db, name="Cap")
    body = {"direction": "OUT", "entry_date": str(business_date()), "amount": 1000, "assignment_ids": [code],
            "cash_agent_id": agent.id}
    first = client.post("/api/cash", json=body, headers=auth_header(users["manager"])).json()
    assert client.post("/api/cash", json=body, headers=auth_header(users["manager"])).status_code == 400
    _void(client, users["ceo"], first["id"])
    assert client.post("/api/cash", json=body, headers=auth_header(users["manager"])).status_code == 201


def test_replacement_links_to_the_voided_entry(client, users, db, client_row):
    wrong = _receipt(client, users["manager"], db, client_row, amount=500).json()
    _void(client, users["ceo"], wrong["id"], "Wrong amount")
    fixed = _receipt(client, users["manager"], db, client_row, amount=600, replaces=wrong["id"])
    assert fixed.status_code == 201, fixed.text
    assert fixed.json()["replaces_entry_id"] == wrong["id"]
    voided = client.get("/api/cash?voided=true", headers=auth_header(users["manager"])).json()
    assert next(e for e in voided if e["id"] == wrong["id"])["replaced_by_entry_id"] == fixed.json()["id"]


def test_replacing_an_active_entry_or_twice_is_refused(client, users, db, client_row):
    active = _receipt(client, users["manager"], db, client_row, amount=500).json()
    res = _receipt(client, users["manager"], db, client_row, amount=700, replaces=active["id"])
    assert res.status_code == 400 and res.json()["detail"] == "Only a voided entry can be replaced."
    _void(client, users["ceo"], active["id"])
    assert _receipt(client, users["manager"], db, client_row, amount=800, replaces=active["id"]).status_code == 201
    twice = _receipt(client, users["manager"], db, client_row, amount=900, replaces=active["id"])
    assert twice.status_code == 400 and twice.json()["detail"] == "That entry has already been replaced."


def test_void_refused_on_a_finalized_project(client, users, db, client_row):
    from app.models import ProjectSettlement
    from app.services.locks import projects_of_entry
    entry = _receipt(client, users["manager"], db, client_row).json()
    (project_id,) = projects_of_entry(db, db.get(CashEntry, entry["id"]))
    db.add(ProjectSettlement(project_id=project_id, status="Finalized"))
    db.commit()
    assert _void(client, users["ceo"], entry["id"]).status_code == 409


def test_overview_leaves_voided_entries_out(client, users, db, client_row):
    entry = _receipt(client, users["manager"], db, client_row, amount=500).json()
    _void(client, users["ceo"], entry["id"])
    months = client.get("/api/cash/overview", headers=auth_header(users["manager"])).json()
    assert sum(m["cash_received"] for m in months) == 0
