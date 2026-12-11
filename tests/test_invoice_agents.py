from decimal import Decimal

from app.models import ClientInvoice, InvoiceAgentEvent
from app.models.settlement import SETTLEMENT_FINALIZED, ProjectSettlement
from tests.conftest import auth_header
from tests.settlement_fixtures import issued_invoice, referral_agent


def test_issue_captures_the_agents_rate_and_commission(client, users, db, client_row):
    agent = referral_agent(db, rate=4.0)
    invoice_id = issued_invoice(client, users, client_row, agent_id=agent.id, taxable=100)
    inv = db.get(ClientInvoice, invoice_id)
    assert inv.agent_commission_rate == Decimal("4.0000")
    assert inv.agent_commission_amount == Decimal("4.000000")
    (event,) = db.query(InvoiceAgentEvent).filter_by(invoice_id=invoice_id).all()
    assert (event.kind, event.new_agent_id, event.new_rate, event.old_rate) == ("captured_at_issue", agent.id, Decimal("4.0000"), None)


def test_a_later_profile_change_never_rewrites_an_issued_invoice(client, users, db, client_row):
    agent = referral_agent(db, rate=4.0)
    first = issued_invoice(client, users, client_row, agent_id=agent.id, taxable=100)
    agent.commission_rate = 5.0
    db.commit()
    second = issued_invoice(client, users, client_row, agent_id=agent.id, taxable=100)
    db.expire_all()
    assert db.get(ClientInvoice, first).agent_commission_rate == Decimal("4.0000")
    assert db.get(ClientInvoice, second).agent_commission_rate == Decimal("5.0000")
    assert db.get(ClientInvoice, second).agent_commission_amount == Decimal("5.000000")


def test_house_agent_captures_zero(client, users, db, client_row):
    invoice_id = issued_invoice(client, users, client_row, agent_id=None, taxable=100)
    inv = db.get(ClientInvoice, invoice_id)
    assert inv.agent_commission_rate == Decimal("0.0000") and inv.agent_commission_amount == Decimal("0.000000")


def test_a_proforma_has_no_captured_rate(client, users, db, client_row):
    from tests.settlement_fixtures import proforma
    invoice_id = proforma(client, users, client_row, taxable=100)
    assert db.get(ClientInvoice, invoice_id).agent_commission_rate is None


# --- Task 6: confirm the historical rate ---

def _uncaptured_via_sql(db, invoice_id):
    """Simulate an invoice issued before capture existed. Its capture event stays (insert-only);
    the confirmation rule looks only at the invoice's captured rate."""
    inv = db.get(ClientInvoice, invoice_id)
    inv.agent_commission_rate = None
    inv.agent_commission_amount = None
    db.commit()


def test_confirming_a_historical_rate(client, users, db, client_row):
    agent = referral_agent(db, rate=7.0)
    invoice_id = issued_invoice(client, users, client_row, agent_id=agent.id, taxable=100)
    _uncaptured_via_sql(db, invoice_id)
    res = client.post(f"/api/invoices/{invoice_id}/agent-rate/confirm", json={"rate": 4, "reason": "Signed MOU says 4%"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    db.expire_all()
    inv = db.get(ClientInvoice, invoice_id)
    assert (inv.agent_commission_rate, inv.agent_commission_amount) == (Decimal("4.0000"), Decimal("4.000000"))
    event = db.query(InvoiceAgentEvent).filter_by(invoice_id=invoice_id, kind="historical_rate_confirmed").one()
    assert (event.old_rate, event.old_amount, event.new_rate, event.reason) == (None, None, Decimal("4.0000"), "Signed MOU says 4%")


def test_confirming_twice_is_refused(client, users, db, client_row):
    agent = referral_agent(db, rate=4.0)
    invoice_id = issued_invoice(client, users, client_row, agent_id=agent.id, taxable=100)
    res = client.post(f"/api/invoices/{invoice_id}/agent-rate/confirm", json={"rate": 4, "reason": "x"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 400
    assert res.json()["detail"] == "This invoice's agent rate is already captured. Use Change agent to correct it."


def test_finance_executive_cannot_confirm(client, users, db, client_row):
    agent = referral_agent(db)
    invoice_id = issued_invoice(client, users, client_row, agent_id=agent.id, taxable=100)
    _uncaptured_via_sql(db, invoice_id)
    res = client.post(f"/api/invoices/{invoice_id}/agent-rate/confirm", json={"rate": 4, "reason": "x"},
                      headers=auth_header(users["exec"]))
    assert res.status_code == 403


def test_reason_is_required(client, users, db, client_row):
    agent = referral_agent(db)
    invoice_id = issued_invoice(client, users, client_row, agent_id=agent.id, taxable=100)
    _uncaptured_via_sql(db, invoice_id)
    res = client.post(f"/api/invoices/{invoice_id}/agent-rate/confirm", json={"rate": 4, "reason": "   "},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 422


def test_confirming_on_a_finalized_project_is_refused(client, users, db, client_row):
    agent = referral_agent(db)
    invoice_id = issued_invoice(client, users, client_row, agent_id=agent.id, taxable=100)
    _uncaptured_via_sql(db, invoice_id)
    db.add(ProjectSettlement(project_id=db.get(ClientInvoice, invoice_id).project_id, status=SETTLEMENT_FINALIZED))
    db.commit()
    res = client.post(f"/api/invoices/{invoice_id}/agent-rate/confirm", json={"rate": 4, "reason": "Signed MOU says 4%"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 409
    assert res.json()["detail"] == "This project's settlement is finalized."
    db.expire_all()
    assert db.get(ClientInvoice, invoice_id).agent_commission_rate is None
    assert db.query(InvoiceAgentEvent).filter_by(invoice_id=invoice_id, kind="historical_rate_confirmed").count() == 0


# --- Task 7: CEO agent change ---

def _change(client, user, invoice_id, agent_id, reason="Wrong agent picked"):
    return client.post(f"/api/invoices/{invoice_id}/agent/change", json={"agent_id": agent_id, "reason": reason},
                       headers=auth_header(user))


def test_ceo_change_recaptures_and_records_both_sides(client, users, db, client_row):
    a = referral_agent(db, rate=4.0, name="Agent A")
    b = referral_agent(db, rate=5.0, name="Agent B")
    invoice_id = issued_invoice(client, users, client_row, agent_id=a.id, taxable=100)
    res = _change(client, users["ceo"], invoice_id, b.id)
    assert res.status_code == 200, res.text
    db.expire_all()
    inv = db.get(ClientInvoice, invoice_id)
    assert (inv.agent_id, inv.agent_commission_rate, inv.agent_commission_amount) == (b.id, Decimal("5.0000"), Decimal("5.000000"))
    e = db.query(InvoiceAgentEvent).filter_by(invoice_id=invoice_id, kind="ceo_agent_change").one()
    assert (e.old_agent_id, e.new_agent_id, e.old_rate, e.new_rate, e.old_amount, e.new_amount, e.reason) == (
        a.id, b.id, Decimal("4.0000"), Decimal("5.0000"), Decimal("4.000000"), Decimal("5.000000"), "Wrong agent picked")


def test_each_change_is_a_new_event(client, users, db, client_row):
    a = referral_agent(db, rate=4.0, name="Agent A")
    b = referral_agent(db, rate=5.0, name="Agent B")
    invoice_id = issued_invoice(client, users, client_row, agent_id=a.id, taxable=100)
    assert _change(client, users["ceo"], invoice_id, b.id).status_code == 200
    assert _change(client, users["ceo"], invoice_id, a.id, "Back to A").status_code == 200
    assert db.query(InvoiceAgentEvent).filter_by(invoice_id=invoice_id, kind="ceo_agent_change").count() == 2


def test_only_the_ceo_can_change(client, users, db, client_row):
    a = referral_agent(db, name="Agent A")
    b = referral_agent(db, name="Agent B")
    invoice_id = issued_invoice(client, users, client_row, agent_id=a.id, taxable=100)
    assert _change(client, users["cfo"], invoice_id, b.id).status_code == 403


def test_change_needs_a_reason(client, users, db, client_row):
    a = referral_agent(db, name="Agent A")
    b = referral_agent(db, name="Agent B")
    invoice_id = issued_invoice(client, users, client_row, agent_id=a.id, taxable=100)
    assert _change(client, users["ceo"], invoice_id, b.id, reason="").status_code == 422


def test_change_refused_on_a_finalized_project(client, users, db, client_row):
    a = referral_agent(db, name="Agent A")
    b = referral_agent(db, name="Agent B")
    invoice_id = issued_invoice(client, users, client_row, agent_id=a.id, taxable=100)
    db.add(ProjectSettlement(project_id=db.get(ClientInvoice, invoice_id).project_id, status=SETTLEMENT_FINALIZED))
    db.commit()
    assert _change(client, users["ceo"], invoice_id, b.id).status_code == 409


def test_general_edit_cannot_change_the_agent_on_an_issued_invoice(client, users, db, client_row):
    a = referral_agent(db, name="Agent A")
    b = referral_agent(db, name="Agent B")
    invoice_id = issued_invoice(client, users, client_row, agent_id=a.id, taxable=100)
    res = client.patch(f"/api/invoices/{invoice_id}", json={"agent_id": b.id}, headers=auth_header(users["ceo"]))
    assert res.status_code == 423
    assert res.json()["detail"] == "Use Change agent to change the agent on an issued invoice."
