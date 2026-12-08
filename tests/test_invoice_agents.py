from decimal import Decimal

from app.models import ClientInvoice, InvoiceAgentEvent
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
