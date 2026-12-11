"""Settlement state: Draft -> Reconciled -> Finalized, reopen back to Draft. Every finalization adds a new,
immutable snapshot version; nothing is overwritten."""

import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.money import StepStatus
from app.models import AgentCashHandover, Project, ProjectSettlement, SettlementEvent, SettlementSnapshot, User
from app.models.settlement import SETTLEMENT_DRAFT, SETTLEMENT_FINALIZED, SETTLEMENT_RECONCILED
from app.schemas.settlement import SettlementView
from app.services import compliance_gate
from app.services.audit import log_action
from app.services.locks import lock_projects, lock_rows
from app.services.settlement import DERIVED_STEPS, Settlement, Step, compute, to_json
from app.services.settlement_loader import load_inputs
from app.services.settlement_privacy import mask_settlement

NOT_CLEARED = "This flow is not cleared by the CA yet. A settlement cannot be finalized."
ENTITY = "Project"


def canonical_hash(snapshot: dict) -> str:
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def note_key(key: str, party: str | None) -> str:
    """How a reconcile note names its step: "{key}:{party}", party empty for project-wide steps."""
    return f"{key}:{party or ''}"


def _project(db: Session, project_id: int) -> Project:
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "Project not found")
    return project


def _row(db: Session, project_id: int, lock: bool = True) -> ProjectSettlement:
    _project(db, project_id)
    if lock:
        lock_projects(db, [project_id])
    row = db.query(ProjectSettlement).filter_by(project_id=project_id).one_or_none()
    if row is None:
        row = ProjectSettlement(project_id=project_id, status=SETTLEMENT_DRAFT)
        db.add(row)
        db.flush()
    lock_rows(db, ProjectSettlement, [row.id])
    db.refresh(row)
    return row


def _expect(row: ProjectSettlement, status: str) -> None:
    if row.status != status:
        raise HTTPException(409, f"The settlement is {row.status}, not {status}.")


def _event(db: Session, row: ProjectSettlement, to_status: str, user: User, reason: str | None = None,
           snapshot_id: int | None = None) -> None:
    db.add(SettlementEvent(project_id=row.project_id, from_status=row.status, to_status=to_status,
                           snapshot_id=snapshot_id, reason=reason, user_id=user.id))
    row.status = to_status


def _refuse_blockers(blockers: list[str]) -> None:
    if blockers:
        raise HTTPException(400, "Resolve first: " + " ".join(blockers))


def _is_difference(step: Step) -> bool:
    """Short, over, or expected with nothing recorded yet. A step with no expected value, or one that never
    records an actual, is not a difference."""
    if step.status in (StepStatus.SHORT, StepStatus.OVER):
        return True
    return step.status == StepStatus.NOT_YET and step.expected is not None and step.key not in DERIVED_STEPS


def _unexplained(result: Settlement, notes: dict[str, str]) -> list[str]:
    """Differences without a note, named for the user."""
    return [f"{s.label} ({s.party})" if s.party else s.label for s in result.steps
            if _is_difference(s) and note_key(s.key, s.party) not in notes]


def _reconciled_notes(db: Session, project_id: int) -> dict[str, str]:
    """The notes saved with the latest move to Reconciled."""
    event = (db.query(SettlementEvent)
             .filter_by(project_id=project_id, to_status=SETTLEMENT_RECONCILED)
             .order_by(SettlementEvent.id.desc()).first())
    return json.loads(event.reason) if event and event.reason else {}


def reconcile(db: Session, project_id: int, user: User, notes: dict[str, str] | None = None) -> None:
    row = _row(db, project_id)
    _expect(row, SETTLEMENT_DRAFT)
    result = compute(load_inputs(db, project_id))
    shown = {"bill_allocations": result.bill_allocations, "blockers": result.blockers}
    _refuse_blockers(mask_settlement(db, shown, user)["blockers"])
    notes = {k: v.strip() for k, v in (notes or {}).items() if v and v.strip()}
    unexplained = _unexplained(result, notes)
    if unexplained:
        raise HTTPException(400, "Add a note for each difference: " + ", ".join(unexplained))
    _event(db, row, SETTLEMENT_RECONCILED, user, reason=json.dumps(notes, sort_keys=True) if notes else None)
    log_action(db, user, "Settlement reconciled", ENTITY, project_id, _project(db, project_id).code)


def unreconcile(db: Session, project_id: int, user: User, reason: str) -> None:
    row = _row(db, project_id)
    _expect(row, SETTLEMENT_RECONCILED)
    _event(db, row, SETTLEMENT_DRAFT, user, reason=reason)
    log_action(db, user, "Settlement un-reconciled", ENTITY, project_id, f"{_project(db, project_id).code}: {reason}")


def finalize(db: Session, project_id: int, user: User, lock: bool = True) -> SettlementSnapshot:
    """``lock=False`` only for a caller that already holds the project lock (the race test)."""
    row = _row(db, project_id, lock=lock)
    _expect(row, SETTLEMENT_RECONCILED)
    if not compliance_gate.is_cleared(db, lock=True):  # FOR SHARE: the CEO cannot turn it off mid-finalize
        raise HTTPException(400, NOT_CLEARED)
    unverified = (db.query(AgentCashHandover.id)
                  .filter(AgentCashHandover.project_id == project_id, AgentCashHandover.voided_at.is_(None),
                          AgentCashHandover.slip_verified_at.is_(None))
                  .order_by(AgentCashHandover.id).all())
    if unverified:
        raise HTTPException(400, "Every handover needs a verified slip: " + ", ".join(f"#{r[0]}" for r in unverified))
    inputs = load_inputs(db, project_id)
    result = compute(inputs)
    _refuse_blockers(result.blockers)
    unexplained = _unexplained(result, _reconciled_notes(db, project_id))
    if unexplained:
        raise HTTPException(400, "A difference appeared after Reconcile with no note: " + ", ".join(unexplained)
                            + ". Un-reconcile and add a note.")
    payload = to_json(result, inputs)
    latest = db.query(func.coalesce(func.max(SettlementSnapshot.version), 0)).filter_by(project_id=project_id).scalar()
    snap = SettlementSnapshot(project_id=project_id, version=latest + 1, snapshot=payload,
                              content_hash=canonical_hash(payload), finalized_by_id=user.id)
    db.add(snap)
    db.flush()
    _event(db, row, SETTLEMENT_FINALIZED, user, snapshot_id=snap.id)
    row.current_snapshot_id = snap.id
    log_action(db, user, "Settlement finalized", ENTITY, project_id,
               f"{_project(db, project_id).code} version {snap.version} hash {snap.content_hash[:12]}")
    return snap


def reopen(db: Session, project_id: int, user: User, reason: str) -> None:
    row = _row(db, project_id)
    _expect(row, SETTLEMENT_FINALIZED)
    version = db.get(SettlementSnapshot, row.current_snapshot_id).version if row.current_snapshot_id else 0
    _event(db, row, SETTLEMENT_DRAFT, user, reason=reason)
    row.current_snapshot_id = None
    log_action(db, user, "Settlement reopened", ENTITY, project_id,
               f"{_project(db, project_id).code} after version {version}: {reason}")


def _steps_by_id(payload: dict) -> dict[str, dict]:
    return {note_key(s["key"], s["party"]): s for s in payload["settlement"]["steps"]}


def changed_steps(live: dict, frozen: dict) -> list[str]:
    """Step ids ("key:party") whose expected or actual differs between the live figures and a snapshot."""
    a, b = _steps_by_id(live), _steps_by_id(frozen)
    return sorted(k for k in a.keys() | b.keys()
                  if any((a.get(k) or {}).get(f) != (b.get(k) or {}).get(f) for f in ("expected", "actual")))


def view(db: Session, project_id: int, user: User) -> SettlementView:
    """The live settlement, or the snapshot in force while Finalized, with what changed since, as ``user``
    may see it."""
    _project(db, project_id)
    row = db.query(ProjectSettlement).filter_by(project_id=project_id).one_or_none()
    inputs = load_inputs(db, project_id)
    live = to_json(compute(inputs), inputs)
    snap = db.get(SettlementSnapshot, row.current_snapshot_id) if row and row.current_snapshot_id else None
    return SettlementView(project_id=project_id, status=row.status if row else SETTLEMENT_DRAFT,
                          cleared=compliance_gate.is_cleared(db), current_version=snap.version if snap else None,
                          settlement=mask_settlement(db, (snap.snapshot if snap else live)["settlement"], user),
                          changed_since_finalized=changed_steps(live, snap.snapshot) if snap else [])
