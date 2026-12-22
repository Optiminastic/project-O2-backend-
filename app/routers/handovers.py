"""Cash handed to referral agents on a project."""

import os
from datetime import datetime

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_roles
from app.core.rbac import CASH_RECORD_ROLES, HISTORY_ROLES, VOID_ROLES
from app.database import get_db
from app.models import AgentCashHandover, User
from app.schemas.handover import HandoverCreate, HandoverOut
from app.schemas.invoice_agent import Reasoned
from app.services import handovers, storage
from app.services.numbering import BUSINESS_TZ

router = APIRouter(prefix="/projects", tags=["handovers"])


def _name(db: Session, user_id: int | None) -> str | None:
    u = db.get(User, user_id) if user_id else None
    return u.name if u else None


def _out(db: Session, h: AgentCashHandover) -> HandoverOut:
    return HandoverOut(
        id=h.id, agent_id=h.agent_id, agent_name=h.agent.business_name, amount=float(h.amount),
        handover_date=h.handover_date, received_by=h.received_by, created_by_id=h.created_by_id,
        created_by_name=_name(db, h.created_by_id),
        slip_name=h.slip_name, slip_uploaded_at=h.slip_uploaded_at, slip_uploaded_by_id=h.slip_uploaded_by_id,
        slip_uploaded_by_name=_name(db, h.slip_uploaded_by_id),
        slip_verified_at=h.slip_verified_at, slip_verified_by_name=_name(db, h.slip_verified_by_id),
        voided_at=h.voided_at, voided_by_name=_name(db, h.voided_by_id), void_reason=h.void_reason,
        state=handovers.evidence_state(h),
    )


@router.get("/{project_id}/handovers", response_model=list[HandoverOut])
def list_handovers(project_id: int, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    rows = db.query(AgentCashHandover).filter_by(project_id=project_id).order_by(AgentCashHandover.id).all()
    return [_out(db, h) for h in rows]


@router.post("/{project_id}/handovers", response_model=HandoverOut, status_code=201)
def create_handover(project_id: int, payload: HandoverCreate, db: Session = Depends(get_db),
                    user: User = Depends(require_roles(*CASH_RECORD_ROLES))):
    if payload.handover_date > datetime.now(BUSINESS_TZ).date():
        raise HTTPException(400, "The date cannot be in the future.")
    h = handovers.record_handover(db, project_id, payload.agent_id, payload.amount, payload.handover_date,
                                  payload.received_by, user)
    db.commit()
    db.refresh(h)
    return _out(db, h)


@router.post("/{project_id}/handovers/{handover_id}/slip", response_model=HandoverOut)
async def upload_slip(project_id: int, handover_id: int, file: UploadFile = File(...), db: Session = Depends(get_db),
                      user: User = Depends(require_roles(*CASH_RECORD_ROLES))):
    content = await file.read()
    name = os.path.basename(file.filename or "slip")[:200]
    h = handovers.attach_slip(db, project_id, handover_id, content, name, file.content_type, user)
    db.commit()
    db.refresh(h)
    return _out(db, h)


@router.get("/{project_id}/handovers/{handover_id}/slip")
def download_slip(project_id: int, handover_id: int, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    h = db.get(AgentCashHandover, handover_id)
    if h is None or h.project_id != project_id or not h.slip_path:
        raise HTTPException(404, "Slip not found")
    url = storage.resolve_url(h.slip_path)
    if url:
        return RedirectResponse(url)
    if not os.path.exists(h.slip_path):
        raise HTTPException(404, "The slip file is missing")
    return FileResponse(h.slip_path, filename=h.slip_name or "slip")


@router.post("/{project_id}/handovers/{handover_id}/verify", response_model=HandoverOut)
def verify(project_id: int, handover_id: int, db: Session = Depends(get_db),
           user: User = Depends(require_roles(*HISTORY_ROLES))):
    h = handovers.verify_slip(db, project_id, handover_id, user)
    db.commit()
    db.refresh(h)
    return _out(db, h)


@router.post("/{project_id}/handovers/{handover_id}/void", response_model=HandoverOut)
def void(project_id: int, handover_id: int, payload: Reasoned, db: Session = Depends(get_db),
         user: User = Depends(require_roles(*VOID_ROLES))):
    h = handovers.void_handover(db, project_id, handover_id, payload.reason, user)
    db.commit()
    db.refresh(h)
    return _out(db, h)
