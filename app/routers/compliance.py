"""The CA clearance gate: status for everyone, switching for the CEO, history and letters for the CEO and CFO."""

import os

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_roles
from app.core.rbac import FINALIZE_ROLES, REOPEN_ROLES
from app.database import get_db
from app.models import CaClearanceEvent, User
from app.schemas.compliance import ClearanceEventOut, GateOut
from app.schemas.invoice_agent import Reasoned
from app.services import compliance_gate, storage
from app.services.audit import log_action

router = APIRouter(prefix="/compliance", tags=["compliance"])

MAX_NOTE_LENGTH = 2000


def _name(db: Session, user_id: int | None) -> str | None:
    u = db.get(User, user_id) if user_id else None
    return u.name if u else None


def _status(db: Session) -> GateOut:
    gate = compliance_gate.current_gate(db)
    event = db.get(CaClearanceEvent, gate.current_event_id) if gate and gate.current_event_id else None
    return GateOut(enabled=bool(gate and gate.enabled), since=event.created_at if event else None,
                   by_name=_name(db, event.user_id) if event else None)


@router.get("/cash-settlement", response_model=GateOut)
def gate_status(db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    return _status(db)


@router.post("/cash-settlement/enable", response_model=GateOut)
async def enable_gate(letter: UploadFile = File(...), note: str | None = Form(None, max_length=MAX_NOTE_LENGTH),
                      db: Session = Depends(get_db), user: User = Depends(require_roles(*REOPEN_ROLES))):
    content = await letter.read()
    name = os.path.basename(letter.filename or "clearance-letter.pdf")[:200]
    compliance_gate.enable(db, user, content, name, letter.content_type, note)
    db.commit()
    return _status(db)


@router.post("/cash-settlement/disable", response_model=GateOut)
def disable_gate(payload: Reasoned, db: Session = Depends(get_db), user: User = Depends(require_roles(*REOPEN_ROLES))):
    compliance_gate.disable(db, user, payload.reason)
    db.commit()
    return _status(db)


@router.get("/cash-settlement/history", response_model=list[ClearanceEventOut])
def gate_history(db: Session = Depends(get_db), _: User = Depends(require_roles(*FINALIZE_ROLES))):
    events = (db.query(CaClearanceEvent).filter(CaClearanceEvent.gate_key == compliance_gate.CASH_SETTLEMENT_GATE)
              .order_by(CaClearanceEvent.id.desc()).all())
    return [ClearanceEventOut(id=e.id, action=e.action, document_name=e.document_name, document_sha256=e.document_sha256,
                              note=e.note, reason=e.reason, user_name=_name(db, e.user_id), created_at=e.created_at)
            for e in events]


@router.get("/cash-settlement/letters/{event_id}")
def download_letter(event_id: int, db: Session = Depends(get_db), user: User = Depends(require_roles(*FINALIZE_ROLES))):
    event = db.get(CaClearanceEvent, event_id)
    if event is None or event.gate_key != compliance_gate.CASH_SETTLEMENT_GATE or not event.document_path:
        raise HTTPException(404, "Letter not found")
    url = storage.resolve_url(event.document_path)
    if not url and not os.path.exists(event.document_path):
        raise HTTPException(404, "The letter file is missing")
    gate = compliance_gate.current_gate(db)
    log_action(db, user, "Downloaded CA clearance letter", compliance_gate.ENTITY, gate.id if gate else None,
               f"event #{event_id}")
    db.commit()
    if url:
        return RedirectResponse(url)
    return FileResponse(event.document_path, filename=event.document_name or "clearance-letter.pdf")
