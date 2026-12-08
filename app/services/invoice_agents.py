"""An invoice's agent commission: captured at issue, confirmed for older invoices, changed by the CEO.

Every capture, confirmation and change writes an insert-only InvoiceAgentEvent and an audit entry.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.money import dec, pct, rate
from app.models import Agent, ClientInvoice, InvoiceAgentEvent, InvoiceStatus, User
from app.models.settlement import (
    AGENT_EVENT_CAPTURED,
    AGENT_EVENT_CEO_CHANGE,
    AGENT_EVENT_HISTORICAL,
    SETTLEMENT_FINALIZED,
)
from app.services.agents import resolve_agent_id
from app.services.audit import log_action
from app.services.locks import FINALIZED_MESSAGE, assert_not_finalized, lock_projects, lock_rows, settlement_status

ENTITY = "ClientInvoice"
ALREADY_CAPTURED = "This invoice's agent rate is already captured. Use Change agent to correct it."
NOT_ISSUED = "Only an issued tax invoice has an agent commission."
MAX_BATCH = 200
ONE_AGENT = "A batch must be invoices of one agent."
USE_CHANGE_AGENT = "Use Change agent to change the agent on an issued invoice."


@dataclass(frozen=True)
class BatchRow:
    invoice_id: int
    number: str | None
    agent_id: int | None
    agent_name: str | None
    taxable: Decimal
    commission: Decimal
    ok: bool
    problem: str | None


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


def _problem(db: Session, invoice: ClientInvoice) -> str | None:
    if not invoice.invoice_number or invoice.status == InvoiceStatus.CANCELLED:
        return NOT_ISSUED
    if invoice.agent_commission_rate is not None:
        return ALREADY_CAPTURED
    if invoice.project_id and settlement_status(db, invoice.project_id) == SETTLEMENT_FINALIZED:
        return FINALIZED_MESSAGE
    return None


def preview_rates(db: Session, invoice_ids: list[int], agent_rate: Decimal) -> list[BatchRow]:
    rows = []
    for invoice_id in invoice_ids:
        inv = db.get(ClientInvoice, invoice_id)
        if inv is None:
            rows.append(BatchRow(invoice_id, None, None, None, Decimal(0), Decimal(0), False, "Invoice not found"))
            continue
        agent = db.get(Agent, inv.agent_id) if inv.agent_id else None
        problem = _problem(db, inv)
        rows.append(BatchRow(inv.id, inv.invoice_number, inv.agent_id, agent.business_name if agent else None,
                             dec(inv.taxable_value), commission_for(inv.taxable_value, agent_rate), problem is None, problem))
    return rows


def confirm_rates(db: Session, invoice_ids: list[int], agent_rate: Decimal, reason: str, user: User) -> str:
    """Confirm one rate for several invoices of one agent. All or nothing: any problem raises before any write."""
    unlocked = [db.get(ClientInvoice, i) for i in invoice_ids]
    if any(inv is None for inv in unlocked):
        raise HTTPException(404, "Invoice not found")
    lock_projects(db, [inv.project_id for inv in unlocked if inv.project_id])
    invoices = lock_rows(db, ClientInvoice, invoice_ids)
    for inv in invoices:
        db.refresh(inv)
    if len({inv.agent_id for inv in invoices}) != 1:
        raise HTTPException(400, ONE_AGENT)
    for inv in invoices:
        problem = _problem(db, inv)
        if problem:
            detail = problem if len(invoices) == 1 else f"{inv.invoice_number or inv.id}: {problem}"
            raise HTTPException(409 if problem == FINALIZED_MESSAGE else 400, detail)
    batch_id = str(uuid.uuid4())
    agent = db.get(Agent, invoices[0].agent_id) if invoices[0].agent_id else None
    for inv in invoices:
        amount = _set(inv, agent_rate)
        db.add(InvoiceAgentEvent(invoice_id=inv.id, kind=AGENT_EVENT_HISTORICAL, new_agent_id=inv.agent_id,
                                 new_rate=agent_rate, new_amount=amount, reason=reason, user_id=user.id, batch_id=batch_id))
        log_action(db, user, "Confirmed historical agent rate", ENTITY, inv.id,
                   f"{inv.invoice_number} {agent.business_name if agent else '-'} {agent_rate}% = Rs {amount}: {reason} (batch {batch_id})")
    return batch_id


def confirm_historical_rate(db: Session, invoice_id: int, agent_rate: Decimal, reason: str, user: User) -> str:
    return confirm_rates(db, [invoice_id], agent_rate, reason, user)


def change_agent(db: Session, invoice_id: int, new_agent_id: int, reason: str, user: User) -> ClientInvoice:
    invoice = locked_issued_invoice(db, invoice_id)
    new_agent = db.get(Agent, resolve_agent_id(db, new_agent_id))
    old_agent = db.get(Agent, invoice.agent_id) if invoice.agent_id else None
    old_rate, old_amount = invoice.agent_commission_rate, invoice.agent_commission_amount
    new_rate = rate(new_agent.commission_rate)
    invoice.agent_id = new_agent.id
    new_amount = _set(invoice, new_rate)
    db.add(InvoiceAgentEvent(invoice_id=invoice.id, kind=AGENT_EVENT_CEO_CHANGE,
                             old_agent_id=old_agent.id if old_agent else None, new_agent_id=new_agent.id,
                             old_rate=old_rate, new_rate=new_rate, old_amount=old_amount, new_amount=new_amount,
                             reason=reason, user_id=user.id))
    log_action(db, user, "Changed invoice agent", ENTITY, invoice.id,
               f"{invoice.invoice_number} {old_agent.business_name if old_agent else '-'} {old_rate}% Rs {old_amount} -> "
               f"{new_agent.business_name} {new_rate}% Rs {new_amount}: {reason}")
    return invoice
