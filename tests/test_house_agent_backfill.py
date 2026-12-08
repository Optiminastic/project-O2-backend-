from decimal import Decimal

from app.database import engine
from app.models import AuditLog, ClientInvoice, InvoiceAgentEvent
from app.schema_upgrades import backfill_house_agent_commission
from tests.settlement_fixtures import issued_invoice, referral_agent


def _as_if_issued_before_capture(db, *ids):
    for i in ids:
        inv = db.get(ClientInvoice, i)
        inv.agent_commission_rate = None
        inv.agent_commission_amount = None
    db.commit()


def test_older_opti_invoices_get_zero_with_an_event_and_an_audit_row(client, users, db, client_row):
    opti_invoice = issued_invoice(client, users, client_row, agent_id=None, taxable=100)  # client_row's agent is Opti
    other = issued_invoice(client, users, client_row, agent_id=referral_agent(db).id, taxable=100)
    _as_if_issued_before_capture(db, opti_invoice, other)
    assert backfill_house_agent_commission(engine) == 1
    db.expire_all()
    inv = db.get(ClientInvoice, opti_invoice)
    assert (inv.agent_commission_rate, inv.agent_commission_amount) == (Decimal("0"), Decimal("0"))
    event = db.query(InvoiceAgentEvent).filter_by(invoice_id=opti_invoice, kind="house_agent_zero").one()
    assert (event.old_rate, event.new_rate, event.new_amount, event.user_id) == (None, Decimal("0"), Decimal("0"), None)
    assert event.reason == "Fixed rule: the in-house agent earns no commission."
    audit = db.query(AuditLog).filter_by(action="Recorded in-house agent commission", entity_id=opti_invoice).one()
    assert (audit.actor_name, audit.actor_role) == ("System", "SYSTEM")
    assert db.get(ClientInvoice, other).agent_commission_rate is None  # other agents stay "Rate not captured"


def test_backfill_is_idempotent(client, users, db, client_row):
    opti_invoice = issued_invoice(client, users, client_row, agent_id=None, taxable=100)
    _as_if_issued_before_capture(db, opti_invoice)
    assert backfill_house_agent_commission(engine) == 1
    assert backfill_house_agent_commission(engine) == 0
    assert db.query(InvoiceAgentEvent).filter_by(invoice_id=opti_invoice, kind="house_agent_zero").count() == 1


def test_cancelled_opti_invoices_are_backfilled_too(client, users, db, client_row):
    from app.models import InvoiceStatus
    cancelled = issued_invoice(client, users, client_row, agent_id=None, taxable=100)
    _as_if_issued_before_capture(db, cancelled)
    db.get(ClientInvoice, cancelled).status = InvoiceStatus.CANCELLED
    db.commit()
    assert backfill_house_agent_commission(engine) == 1
    db.expire_all()
    inv = db.get(ClientInvoice, cancelled)
    assert (inv.agent_commission_rate, inv.agent_commission_amount) == (Decimal("0"), Decimal("0"))
    assert db.query(AuditLog).filter_by(action="Recorded in-house agent commission", entity_id=cancelled).count() == 1


def test_proformas_are_left_alone(client, users, db, client_row):
    from tests.settlement_fixtures import proforma
    pid = proforma(client, users, client_row, taxable=100)  # created, never issued: invoice_number is null
    backfill_house_agent_commission(engine)
    assert db.get(ClientInvoice, pid).agent_commission_rate is None
