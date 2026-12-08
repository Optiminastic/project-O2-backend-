"""An invoice's agent commission: captured at issue, confirmed for older invoices, changed by the CEO.

Every capture, confirmation and change writes an insert-only InvoiceAgentEvent and an audit entry.
"""

from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.money import dec, pct, rate
from app.models import Agent, ClientInvoice, InvoiceAgentEvent, User
from app.models.settlement import AGENT_EVENT_CAPTURED
from app.services.audit import log_action

ENTITY = "ClientInvoice"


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
