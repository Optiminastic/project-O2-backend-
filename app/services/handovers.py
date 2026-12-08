"""Cash handed to referral agents: recorded, evidenced by a signed slip a second person verifies, voided never deleted."""

from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import Agent, AgentCashHandover, Project, User
from app.services import storage
from app.services.audit import log_action
from app.services.cash_rules import cash_received_on_project, handed_over_on_project
from app.services.locks import assert_not_finalized, lock_projects, lock_rows

ENTITY = "AgentCashHandover"
SLIP_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
MAX_SLIP_BYTES = 10 * 1024 * 1024
SLIP_ALREADY_VERIFIED = "This slip is already verified. Void the handover and record it again to change the slip."


def evidence_state(h: AgentCashHandover) -> str:
    if h.voided_at:
        return "voided"
    if h.slip_verified_at:
        return "slip_verified"
    if h.slip_path:
        return "slip_uploaded"
    return "handed_over"


def _locked(db: Session, project_id: int, handover_id: int) -> AgentCashHandover:
    if db.get(Project, project_id) is None:
        raise HTTPException(404, "Project not found")
    lock_projects(db, [project_id])
    rows = lock_rows(db, AgentCashHandover, [handover_id])
    if not rows or rows[0].project_id != project_id:
        raise HTTPException(404, "Handover not found")
    return rows[0]


def record_handover(db: Session, project_id: int, agent_id: int, amount: Decimal, handover_date: date,
                    received_by: str, user: User) -> AgentCashHandover:
    if db.get(Project, project_id) is None:
        raise HTTPException(404, "Project not found")
    agent = db.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(404, "Agent not found")
    if agent.is_house:
        raise HTTPException(400, "Direct clients have no referral agent to hand cash to.")
    lock_projects(db, [project_id])
    assert_not_finalized(db, [project_id])
    left = cash_received_on_project(db, project_id) - handed_over_on_project(db, project_id)
    if amount > left:
        raise HTTPException(400, f"Only ₹{max(left, Decimal(0)):,.2f} of cash is left on this project to hand over.")
    h = AgentCashHandover(project_id=project_id, agent_id=agent.id, amount=amount, handover_date=handover_date,
                          received_by=received_by, created_by_id=user.id)
    db.add(h)
    db.flush()
    log_action(db, user, "Recorded agent handover", ENTITY, h.id,
               f"₹{amount:,.2f} to {agent.business_name}, received by {received_by}")
    return h


def attach_slip(db: Session, project_id: int, handover_id: int, content: bytes, filename: str,
                content_type: str | None, user: User) -> AgentCashHandover:
    if content_type not in SLIP_TYPES:
        raise HTTPException(400, "Upload the slip as a PDF or an image.")
    if not content:
        raise HTTPException(400, "The slip file is empty.")
    if len(content) > MAX_SLIP_BYTES:
        raise HTTPException(400, "The slip is larger than 10 MB.")
    h = _locked(db, project_id, handover_id)
    assert_not_finalized(db, [project_id])
    if h.voided_at:
        raise HTTPException(400, "This handover is voided.")
    if h.slip_verified_at:
        raise HTTPException(400, SLIP_ALREADY_VERIFIED)
    h.slip_path = storage.save(content, filename, content_type)
    h.slip_name = filename
    h.slip_uploaded_by_id = user.id
    h.slip_uploaded_at = datetime.now(timezone.utc)
    log_action(db, user, "Uploaded handover slip", ENTITY, h.id, f"#{h.id} {filename}")
    return h


def verify_slip(db: Session, project_id: int, handover_id: int, user: User) -> AgentCashHandover:
    h = _locked(db, project_id, handover_id)
    assert_not_finalized(db, [project_id])
    if h.voided_at:
        raise HTTPException(400, "This handover is voided.")
    if not h.slip_path:
        raise HTTPException(400, "Upload the signed slip first.")
    if h.slip_uploaded_by_id == user.id:
        raise HTTPException(403, "The person who uploaded the slip cannot verify it.")
    h.slip_verified_by_id = user.id
    h.slip_verified_at = datetime.now(timezone.utc)
    log_action(db, user, "Verified handover slip", ENTITY, h.id, f"#{h.id}")
    return h


def void_handover(db: Session, project_id: int, handover_id: int, reason: str, user: User) -> AgentCashHandover:
    h = _locked(db, project_id, handover_id)
    assert_not_finalized(db, [project_id])
    if h.voided_at:
        raise HTTPException(400, "This handover is already voided.")
    h.voided_at = datetime.now(timezone.utc)
    h.voided_by_id = user.id
    h.void_reason = reason
    log_action(db, user, "Voided agent handover", ENTITY, h.id, f"#{h.id} ₹{h.amount:,.2f}: {reason}")
    return h
