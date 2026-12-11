"""A project's cash settlement: live figures, state transitions and snapshot versions."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_roles
from app.core.rbac import FINALIZE_ROLES, RECONCILE_ROLES, REOPEN_ROLES
from app.database import get_db
from app.models import SettlementEvent, SettlementSnapshot, User
from app.schemas.invoice_agent import Reasoned
from app.schemas.settlement import EventOut, ReconcileIn, SettlementView, SnapshotOut, SnapshotSummary, VersionsOut
from app.services import settlement_state
from app.services.settlement_privacy import mask_settlement

router = APIRouter(prefix="/projects", tags=["settlement"])


def _names(db: Session, user_ids: set[int | None]) -> dict[int, str]:
    ids = {i for i in user_ids if i}
    return {u.id: u.name for u in db.query(User).filter(User.id.in_(ids))} if ids else {}


def _summary(s: SettlementSnapshot, names: dict[int, str]) -> dict:
    return {"version": s.version, "finalized_by_name": names.get(s.finalized_by_id), "finalized_at": s.finalized_at,
            "content_hash": s.content_hash}


@router.get("/{project_id}/settlement", response_model=SettlementView)
def get_settlement(project_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return settlement_state.view(db, project_id, user)


@router.get("/{project_id}/settlement/versions", response_model=VersionsOut)
def versions(project_id: int, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    snaps = db.query(SettlementSnapshot).filter_by(project_id=project_id).order_by(SettlementSnapshot.version).all()
    events = db.query(SettlementEvent).filter_by(project_id=project_id).order_by(SettlementEvent.id).all()
    names = _names(db, {s.finalized_by_id for s in snaps} | {e.user_id for e in events})
    version_of = {s.id: s.version for s in snaps}
    return VersionsOut(
        snapshots=[SnapshotSummary(**_summary(s, names)) for s in snaps],
        events=[EventOut(from_status=e.from_status, to_status=e.to_status, reason=e.reason,
                         user_name=names.get(e.user_id), created_at=e.created_at,
                         snapshot_version=version_of.get(e.snapshot_id)) for e in events])


@router.get("/{project_id}/settlement/versions/{version}", response_model=SnapshotOut)
def one_version(project_id: int, version: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    s = db.query(SettlementSnapshot).filter_by(project_id=project_id, version=version).one_or_none()
    if s is None:
        raise HTTPException(404, "Version not found")
    return SnapshotOut(**_summary(s, _names(db, {s.finalized_by_id})),
                       hash_valid=settlement_state.canonical_hash(s.snapshot) == s.content_hash,
                       settlement=mask_settlement(db, s.snapshot["settlement"], user))


@router.post("/{project_id}/settlement/reconcile", response_model=SettlementView)
def reconcile(project_id: int, payload: ReconcileIn, db: Session = Depends(get_db),
              user: User = Depends(require_roles(*RECONCILE_ROLES))):
    settlement_state.reconcile(db, project_id, user, payload.notes)
    db.commit()
    return settlement_state.view(db, project_id, user)


@router.post("/{project_id}/settlement/unreconcile", response_model=SettlementView)
def unreconcile(project_id: int, payload: Reasoned, db: Session = Depends(get_db),
                user: User = Depends(require_roles(*RECONCILE_ROLES))):
    settlement_state.unreconcile(db, project_id, user, payload.reason)
    db.commit()
    return settlement_state.view(db, project_id, user)


@router.post("/{project_id}/settlement/finalize", response_model=SettlementView)
def finalize(project_id: int, db: Session = Depends(get_db), user: User = Depends(require_roles(*FINALIZE_ROLES))):
    settlement_state.finalize(db, project_id, user)
    db.commit()
    return settlement_state.view(db, project_id, user)


@router.post("/{project_id}/settlement/reopen", response_model=SettlementView)
def reopen(project_id: int, payload: Reasoned, db: Session = Depends(get_db),
           user: User = Depends(require_roles(*REOPEN_ROLES))):
    settlement_state.reopen(db, project_id, user, payload.reason)
    db.commit()
    return settlement_state.view(db, project_id, user)
