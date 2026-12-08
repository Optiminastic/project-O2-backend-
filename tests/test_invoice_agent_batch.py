from decimal import Decimal

from app.models import ClientInvoice, InvoiceAgentEvent
from app.models.settlement import SETTLEMENT_FINALIZED, ProjectSettlement
from tests.conftest import auth_header
from tests.settlement_fixtures import issued_invoice, referral_agent


def _uncapture(db, *ids):
    for i in ids:
        inv = db.get(ClientInvoice, i)
        inv.agent_commission_rate = None
        inv.agent_commission_amount = None
    db.commit()


def _three(client, users, db, client_row, agent):
    ids = [issued_invoice(client, users, client_row, agent_id=agent.id, taxable=t) for t in (100, 250, 1000)]
    _uncapture(db, *ids)
    return ids


def test_preview_shows_each_commission_and_saves_nothing(client, users, db, client_row):
    agent = referral_agent(db, rate=9.0)
    ids = _three(client, users, db, client_row, agent)
    res = client.post("/api/invoices/agent-rate/batch/preview", json={"invoice_ids": ids, "rate": 4},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert [r["commission"] for r in res.json()] == [4.0, 10.0, 40.0]
    assert all(r["ok"] for r in res.json())
    db.expire_all()
    assert all(db.get(ClientInvoice, i).agent_commission_rate is None for i in ids)


def test_confirm_writes_one_event_per_invoice_with_one_batch_id(client, users, db, client_row):
    agent = referral_agent(db, rate=9.0)
    ids = _three(client, users, db, client_row, agent)
    res = client.post("/api/invoices/agent-rate/batch/confirm",
                      json={"invoice_ids": ids, "rate": 4, "reason": "Agent MOU dated 1 Apr 2026"},
                      headers=auth_header(users["cfo"]))
    assert res.status_code == 200, res.text
    batch_id = res.json()["batch_id"]
    events = db.query(InvoiceAgentEvent).filter(InvoiceAgentEvent.kind == "historical_rate_confirmed").all()
    assert sorted(e.invoice_id for e in events) == sorted(ids)
    assert {e.batch_id for e in events} == {batch_id}
    assert {e.reason for e in events} == {"Agent MOU dated 1 Apr 2026"}
    db.expire_all()
    assert [db.get(ClientInvoice, i).agent_commission_amount for i in ids] == [Decimal("4"), Decimal("10"), Decimal("40")]


def test_a_batch_with_one_captured_invoice_changes_nothing(client, users, db, client_row):
    agent = referral_agent(db, rate=9.0)
    ids = _three(client, users, db, client_row, agent)
    captured = issued_invoice(client, users, client_row, agent_id=agent.id, taxable=500)  # rate captured at issue
    res = client.post("/api/invoices/agent-rate/batch/confirm",
                      json={"invoice_ids": ids + [captured], "rate": 4, "reason": "x"}, headers=auth_header(users["manager"]))
    assert res.status_code == 400
    assert "already captured" in res.json()["detail"]
    assert db.get(ClientInvoice, captured).invoice_number in res.json()["detail"]
    db.expire_all()
    assert all(db.get(ClientInvoice, i).agent_commission_rate is None for i in ids)
    assert db.get(ClientInvoice, captured).agent_commission_rate == Decimal("9")


def test_a_mixed_agent_batch_is_refused(client, users, db, client_row):
    a = referral_agent(db, name="Agent A")
    b = referral_agent(db, name="Agent B")
    ids = [issued_invoice(client, users, client_row, agent_id=a.id, taxable=100),
           issued_invoice(client, users, client_row, agent_id=b.id, taxable=100)]
    _uncapture(db, *ids)
    res = client.post("/api/invoices/agent-rate/batch/confirm", json={"invoice_ids": ids, "rate": 4, "reason": "x"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 400
    assert res.json()["detail"] == "A batch must be invoices of one agent."


def test_batch_limits_and_roles(client, users, db, client_row):
    agent = referral_agent(db)
    ids = _three(client, users, db, client_row, agent)
    body = {"invoice_ids": ids, "rate": 4, "reason": "x"}
    assert client.post("/api/invoices/agent-rate/batch/confirm", json=body, headers=auth_header(users["exec"])).status_code == 403
    too_many = {"invoice_ids": list(range(1, 202)), "rate": 4, "reason": "x"}
    assert client.post("/api/invoices/agent-rate/batch/confirm", json=too_many, headers=auth_header(users["manager"])).status_code == 422
    dupes = {"invoice_ids": [ids[0], ids[0]], "rate": 4, "reason": "x"}
    assert client.post("/api/invoices/agent-rate/batch/confirm", json=dupes, headers=auth_header(users["manager"])).status_code == 422


def test_single_confirm_route_still_resolves_next_to_batch_routes(client, users, db, client_row):
    agent = referral_agent(db, rate=9.0)
    (invoice_id,) = _three(client, users, db, client_row, agent)[:1]
    res = client.post(f"/api/invoices/{invoice_id}/agent-rate/confirm", json={"rate": 4, "reason": "MOU"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    event = db.query(InvoiceAgentEvent).filter_by(invoice_id=invoice_id, kind="historical_rate_confirmed").one()
    assert event.batch_id


def _nothing_changed(db, ids):
    db.expire_all()
    assert all(db.get(ClientInvoice, i).agent_commission_rate is None for i in ids)
    assert db.query(InvoiceAgentEvent).filter(InvoiceAgentEvent.kind == "historical_rate_confirmed").count() == 0


def test_a_batch_in_a_finalized_project_is_refused_naming_the_invoice(client, users, db, client_row):
    agent = referral_agent(db, rate=9.0)
    ids = _three(client, users, db, client_row, agent)
    db.add(ProjectSettlement(project_id=db.get(ClientInvoice, ids[1]).project_id, status=SETTLEMENT_FINALIZED))
    db.commit()
    res = client.post("/api/invoices/agent-rate/batch/confirm", json={"invoice_ids": ids, "rate": 4, "reason": "x"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 409
    assert db.get(ClientInvoice, ids[0]).invoice_number in res.json()["detail"]
    _nothing_changed(db, ids)


def test_a_batch_with_a_not_issued_invoice_is_refused_naming_the_invoice(client, users, db, client_row):
    agent = referral_agent(db, rate=9.0)
    ids = _three(client, users, db, client_row, agent)
    bad = db.get(ClientInvoice, ids[2])
    bad.invoice_number = None
    db.commit()
    res = client.post("/api/invoices/agent-rate/batch/confirm", json={"invoice_ids": ids, "rate": 4, "reason": "x"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 400
    assert res.json()["detail"].startswith(f"{ids[2]}: ")
    _nothing_changed(db, ids)
