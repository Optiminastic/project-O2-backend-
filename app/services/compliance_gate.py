"""The CA clearance gate for the cash settlement flow. Off until the CEO turns it on with the CA's letter.

Turning it off blocks future finalizations only; finalized snapshots never change. A missing gate
row (the admin wipe deletes it) reads as off; switching recreates it, off, before changing it.
"""

import hashlib

from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import CaClearanceEvent, ComplianceGate, User
from app.services import storage
from app.services.audit import log_action

CASH_SETTLEMENT_GATE = "cash_settlement"
LETTER_TYPES = {"application/pdf"}
MAX_LETTER_BYTES = 10 * 1024 * 1024
ENTITY = "ComplianceGate"


def current_gate(db: Session, lock: str | None = None) -> ComplianceGate | None:
    """The gate row, or None when it does not exist. Never writes."""
    q = db.query(ComplianceGate).filter(ComplianceGate.key == CASH_SETTLEMENT_GATE)
    if lock == "share":
        q = q.with_for_update(read=True)
    elif lock == "update":
        q = q.with_for_update()
    return q.one_or_none()


def _gate(db: Session) -> ComplianceGate:
    """The gate row locked for update, recreated off if it is missing."""
    # ON CONFLICT so two CEOs switching at once cannot both try to create the row.
    db.execute(insert(ComplianceGate).values(key=CASH_SETTLEMENT_GATE, enabled=False)
               .on_conflict_do_nothing(index_elements=["key"]))
    return current_gate(db, "update")


def is_cleared(db: Session, lock: bool = False) -> bool:
    gate = current_gate(db, "share" if lock else None)
    return bool(gate and gate.enabled)


def enable(db: Session, user: User, content: bytes, filename: str, content_type: str | None,
           note: str | None) -> CaClearanceEvent:
    if content_type not in LETTER_TYPES:
        raise HTTPException(400, "Upload the CA's clearance letter as a PDF.")
    if not content or len(content) > MAX_LETTER_BYTES:
        raise HTTPException(400, "The letter must be a PDF of at most 10 MB.")
    gate = _gate(db)
    if gate.enabled:
        raise HTTPException(409, "CA clearance is already on.")
    reference = storage.save(content, filename, content_type)
    event = CaClearanceEvent(gate_key=CASH_SETTLEMENT_GATE, action="enabled", document_path=reference,
                             document_name=filename, document_sha256=hashlib.sha256(content).hexdigest(),
                             note=(note or "").strip() or None, user_id=user.id)
    db.add(event)
    db.flush()
    gate.enabled = True
    gate.current_event_id = event.id
    log_action(db, user, "CA clearance turned on", ENTITY, gate.id,
               f"cash_settlement letter {filename} sha256 {event.document_sha256[:12]}"
               + (f": {event.note}" if event.note else ""))
    return event


def disable(db: Session, user: User, reason: str) -> CaClearanceEvent:
    gate = _gate(db)
    if not gate.enabled:
        raise HTTPException(409, "CA clearance is already off.")
    event = CaClearanceEvent(gate_key=CASH_SETTLEMENT_GATE, action="disabled", reason=reason, user_id=user.id)
    db.add(event)
    db.flush()
    gate.enabled = False
    gate.current_event_id = event.id
    log_action(db, user, "CA clearance turned off", ENTITY, gate.id, f"cash_settlement: {reason}")
    return event
