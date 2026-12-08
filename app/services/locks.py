"""Row locks for cash settlement writes, and the finalized-project guard.

Lock order, always: projects by ascending id, then UPS code rows by ascending id, then the
single entry being changed. Read totals only after the locks are held.
"""

from collections.abc import Iterable

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import CashEntry, Project, ProjectSettlement, ProjectVendor, ProjectVendorService
from app.models.settlement import SETTLEMENT_DRAFT, SETTLEMENT_FINALIZED

FINALIZED_MESSAGE = "This project's settlement is finalized."


def lock_projects(db: Session, project_ids: Iterable[int]) -> None:
    ids = sorted(set(project_ids))
    if ids:
        db.query(Project.id).filter(Project.id.in_(ids)).order_by(Project.id).with_for_update().all()


def lock_rows(db: Session, model: type, ids: Iterable[int]) -> list:
    ids = sorted(set(ids))
    if not ids:
        return []
    return db.query(model).filter(model.id.in_(ids)).order_by(model.id).with_for_update().all()


def projects_of_codes(db: Session, assignment_ids: Iterable[int]) -> list[int]:
    ids = list(set(assignment_ids))
    if not ids:
        return []
    rows = (
        db.query(ProjectVendor.project_id)
        .join(ProjectVendorService, ProjectVendorService.project_vendor_id == ProjectVendor.id)
        .filter(ProjectVendorService.id.in_(ids))
        .distinct()
        .all()
    )
    return sorted(r[0] for r in rows)


def projects_of_entry(db: Session, entry: CashEntry) -> list[int]:
    return projects_of_codes(db, [line.assignment_id for line in entry.lines])


def settlement_status(db: Session, project_id: int) -> str:
    row = db.query(ProjectSettlement.status).filter(ProjectSettlement.project_id == project_id).one_or_none()
    return row[0] if row else SETTLEMENT_DRAFT


def assert_not_finalized(db: Session, project_ids: Iterable[int]) -> None:
    for project_id in project_ids:
        if settlement_status(db, project_id) == SETTLEMENT_FINALIZED:
            raise HTTPException(409, FINALIZED_MESSAGE)
