"""Rules for cash entries: void-only history and replacements.

Every function that changes data takes the row locks itself (see app.services.locks); the caller
commits once at the end of the request.
"""

from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.money import dec
from app.models import AgentCashHandover, CashEntry, CashEntryLine, ProjectVendor, ProjectVendorService, User
from app.models.cash import CASH_IN
from app.services.audit import log_action
from app.services.locks import assert_not_finalized, lock_projects, lock_rows, projects_of_entry

ALREADY_VOIDED = "This cash entry is already voided."
ONLY_VOIDED = "Only a voided entry can be replaced."
ALREADY_REPLACED = "That entry has already been replaced."
SAME_DIRECTION = "A replacement must be the same kind of entry as the one it replaces."
NO_DELETE = "Cash entries cannot be deleted. Void it with a reason."


def _active():
    return CashEntry.voided_at.is_(None)


def cash_received_on_project(db: Session, project_id: int) -> Decimal:
    total = (
        db.query(func.coalesce(func.sum(CashEntryLine.amount), 0.0))
        .join(CashEntry, CashEntryLine.entry_id == CashEntry.id)
        .join(ProjectVendorService, CashEntryLine.assignment_id == ProjectVendorService.id)
        .join(ProjectVendor, ProjectVendorService.project_vendor_id == ProjectVendor.id)
        .filter(ProjectVendor.project_id == project_id, CashEntry.direction == CASH_IN, _active())
        .scalar()
    )
    return dec(total)


def handed_over_on_project(db: Session, project_id: int) -> Decimal:
    total = (
        db.query(func.coalesce(func.sum(AgentCashHandover.amount), 0))
        .filter(AgentCashHandover.project_id == project_id, AgentCashHandover.voided_at.is_(None))
        .scalar()
    )
    return Decimal(total)


def check_replacement(db: Session, replaces_entry_id: int | None, direction: str) -> CashEntry | None:
    """Call after the projects and UPS codes are locked; locks the replaced entry."""
    if replaces_entry_id is None:
        return None
    rows = lock_rows(db, CashEntry, [replaces_entry_id])
    if not rows:
        raise HTTPException(404, "Cash entry not found")
    old = rows[0]
    if not old.is_voided:
        raise HTTPException(400, ONLY_VOIDED)
    if old.direction != direction:
        raise HTTPException(400, SAME_DIRECTION)
    if db.query(CashEntry.id).filter(CashEntry.replaces_entry_id == old.id).first():
        raise HTTPException(400, ALREADY_REPLACED)
    return old


def void_entry(db: Session, entry_id: int, reason: str, user: User) -> CashEntry:
    entry = db.get(CashEntry, entry_id)
    if entry is None:
        raise HTTPException(404, "Cash entry not found")
    project_ids = projects_of_entry(db, entry)
    lock_projects(db, project_ids)
    (entry,) = lock_rows(db, CashEntry, [entry_id])
    if entry.is_voided:
        raise HTTPException(400, ALREADY_VOIDED)
    assert_not_finalized(db, project_ids)
    if entry.direction == CASH_IN:
        for project_id in project_ids:
            share = sum((dec(line.amount) for line in entry.lines
                         if line.assignment.project_vendor.project_id == project_id), Decimal(0))
            left = cash_received_on_project(db, project_id) - share
            handed = handed_over_on_project(db, project_id)
            if handed > left:
                raise HTTPException(400, f"Voiding this receipt leaves ₹{left:,.2f} cash on the project, but "
                                         f"₹{handed:,.2f} has been handed to agents. Void a handover first.")
    entry.voided_at = datetime.now(timezone.utc)
    entry.voided_by_id = user.id
    entry.void_reason = reason
    noun = "cash receipt" if entry.direction == CASH_IN else "cash payout"
    log_action(db, user, f"Voided {noun}", "CashEntry", entry.id, f"#{entry.id} ₹{entry.amount:,.2f}: {reason}")
    return entry
