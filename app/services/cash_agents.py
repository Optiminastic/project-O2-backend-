"""Cash agents: the built-in Group Co agent, and what cash a UPS code has carried so far."""

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.cash import GROUP_CO_CASH_AGENT, CashAgent, CashEntry, CashEntryLine


def ensure_group_co_cash_agent(db: Session) -> CashAgent:
    """Create the Group Co cash agent (0% commission) if it is missing. Idempotent; the caller commits."""
    agent = db.query(CashAgent).filter(CashAgent.is_group_company.is_(True)).first()
    if agent:
        return agent
    agent = CashAgent(name=GROUP_CO_CASH_AGENT, commission_rate=0.0, is_group_company=True, is_active=True)
    db.add(agent)
    db.flush()
    return agent


def cash_by_code(db: Session, assignment_ids: list[int] | None = None) -> dict[tuple[int, str], float]:
    """Cash recorded so far on each UPS code, per direction: {(assignment id, direction): amount}."""
    q = (
        db.query(CashEntryLine.assignment_id, CashEntry.direction, func.sum(CashEntryLine.amount))
        .join(CashEntry, CashEntryLine.entry_id == CashEntry.id)
        .filter(CashEntry.voided_at.is_(None))
        .group_by(CashEntryLine.assignment_id, CashEntry.direction)
    )
    if assignment_ids is not None:
        q = q.filter(CashEntryLine.assignment_id.in_(assignment_ids))
    return {(aid, direction): total or 0.0 for aid, direction, total in q.all()}
