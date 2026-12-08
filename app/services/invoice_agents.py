"""An invoice's agent commission: captured at issue, confirmed for older invoices, changed by the CEO.

Every capture, confirmation and change writes an insert-only InvoiceAgentEvent and an audit entry.
"""

from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.money import dec, pct, rate
from app.models import Agent, ClientInvoice, InvoiceAgentEvent, InvoiceStatus, User
from app.models.settlement import AGENT_EVENT_CAPTURED, AGENT_EVENT_HISTORICAL
from app.services.audit import log_action
from app.services.locks import assert_not_finalized, lock_projects, lock_rows

ENTITY = "ClientInvoice"
ALREADY_CAPTURED = "This invoice's agent rate is already captured. Use Change agent to correct it."
NOT_ISSUED = "Only an issued tax invoice has an agent commission."


def commission_for(taxable: float, agent_rate: Decimal) -> Decimal:
    return pct(dec(taxable), agent_rate)


def _set(invoice: ClientInvoice, agent_rate: Decimal) -> Decimal:
    amount = commission_for(invoice.taxable_value, agent_rate)
    invoice.agent_commission_rate = agent_rate
    invoice.agent_commission_amount = amount
    return amount


def capture_at_issue(db: Session, invoice: ClientInvoice, user: User) -> None:
    agent = db.get(Agent, invoice.agent_id) if invoice.agent_id else None
    agent_rate = rate(agent.commission_rate if agent else 0)
    amount = _set(invoice, agent_rate)
    db.add(InvoiceAgentEvent(invoice_id=invoice.id, kind=AGENT_EVENT_CAPTURED, new_agent_id=invoice.agent_id,
                             new_rate=agent_rate, new_amount=amount, user_id=user.id))
    log_action(db, user, "Captured agent commission", ENTITY, invoice.id,
               f"{invoice.invoice_number} {agent.business_name if agent else '-'} {agent_rate}% = Rs {amount}")


def locked_issued_invoice(db: Session, invoice_id: int) -> ClientInvoice:
    invoice = db.get(ClientInvoice, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Invoice not found")
    if invoice.project_id:
        lock_projects(db, [invoice.project_id])
    (invoice,) = lock_rows(db, ClientInvoice, [invoice_id])
    if not invoice.invoice_number or invoice.status == InvoiceStatus.CANCELLED:
        raise HTTPException(400, NOT_ISSUED)
    if invoice.project_id:
        assert_not_finalized(db, [invoice.project_id])
    return invoice


def confirm_historical_rate(db: Session, invoice_id: int, agent_rate: Decimal, reason: str, user: User) -> ClientInvoice:
    invoice = locked_issued_invoice(db, invoice_id)
    if invoice.agent_commission_rate is not None:
        raise HTTPException(400, ALREADY_CAPTURED)
    amount = _set(invoice, agent_rate)
    db.add(InvoiceAgentEvent(invoice_id=invoice.id, kind=AGENT_EVENT_HISTORICAL, new_agent_id=invoice.agent_id,
                             new_rate=agent_rate, new_amount=amount, reason=reason, user_id=user.id))
    agent = db.get(Agent, invoice.agent_id) if invoice.agent_id else None
    log_action(db, user, "Confirmed historical agent rate", ENTITY, invoice.id,
               f"{invoice.invoice_number} {agent.business_name if agent else '-'} {agent_rate}% = Rs {amount}: {reason}")
    return invoice
