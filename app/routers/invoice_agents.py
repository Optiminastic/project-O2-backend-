"""An issued invoice's agent commission: confirm a historical rate, history."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_roles
from app.core.rbac import AGENT_CHANGE_ROLES, LEADERS as HISTORY_ROLES  # invoice agent rates: leaders
from app.database import get_db
from app.models import Agent, InvoiceAgentEvent, User
from app.schemas.invoice_agent import (
    AgentChange,
    AgentEventOut,
    BatchConfirmIn,
    BatchPreviewIn,
    BatchResultOut,
    BatchRowOut,
    RateConfirm,
)
from app.services import invoice_agents

router = APIRouter(prefix="/invoices", tags=["invoice-agents"])


def _event_out(db: Session, e: InvoiceAgentEvent) -> AgentEventOut:
    def name(agent_id):
        agent = db.get(Agent, agent_id) if agent_id else None
        return agent.business_name if agent else None

    user = db.get(User, e.user_id) if e.user_id else None
    return AgentEventOut(id=e.id, kind=e.kind, old_agent_id=e.old_agent_id, old_agent_name=name(e.old_agent_id),
                         new_agent_id=e.new_agent_id, new_agent_name=name(e.new_agent_id), old_rate=e.old_rate,
                         new_rate=e.new_rate, old_amount=e.old_amount, new_amount=e.new_amount, reason=e.reason,
                         user_name=user.name if user else None, created_at=e.created_at)


# Declared before the /{invoice_id}/... routes so "agent-rate" is never read as an id.
@router.post("/agent-rate/batch/preview", response_model=list[BatchRowOut])
def batch_preview(payload: BatchPreviewIn, db: Session = Depends(get_db),
                  _: User = Depends(require_roles(*HISTORY_ROLES))):
    return [BatchRowOut(**{**r.__dict__, "taxable": float(r.taxable), "commission": float(r.commission)})
            for r in invoice_agents.preview_rates(db, payload.invoice_ids, payload.rate)]


@router.post("/agent-rate/batch/confirm", response_model=BatchResultOut)
def batch_confirm(payload: BatchConfirmIn, db: Session = Depends(get_db),
                  user: User = Depends(require_roles(*HISTORY_ROLES))):
    batch_id = invoice_agents.confirm_rates(db, payload.invoice_ids, payload.rate, payload.reason, user)
    db.commit()
    return BatchResultOut(batch_id=batch_id, invoice_ids=payload.invoice_ids)


@router.get("/{invoice_id}/agent-events", response_model=list[AgentEventOut])
def agent_events(invoice_id: int, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    rows = db.query(InvoiceAgentEvent).filter_by(invoice_id=invoice_id).order_by(InvoiceAgentEvent.id).all()
    return [_event_out(db, e) for e in rows]


@router.post("/{invoice_id}/agent-rate/confirm", response_model=list[AgentEventOut])
def confirm_rate(invoice_id: int, payload: RateConfirm, db: Session = Depends(get_db),
                 user: User = Depends(require_roles(*HISTORY_ROLES))):
    invoice_agents.confirm_historical_rate(db, invoice_id, payload.rate, payload.reason, user)
    db.commit()
    return agent_events(invoice_id, db, user)


@router.post("/{invoice_id}/agent/change", response_model=list[AgentEventOut])
def change_agent(invoice_id: int, payload: AgentChange, db: Session = Depends(get_db),
                 user: User = Depends(require_roles(*AGENT_CHANGE_ROLES))):
    invoice_agents.change_agent(db, invoice_id, payload.agent_id, payload.reason, user)
    db.commit()
    return agent_events(invoice_id, db, user)
