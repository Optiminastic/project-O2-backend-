"""Rules for cash entries: void-only history and replacements.

Every function that changes data takes the row locks itself (see app.services.locks); the caller
commits once at the end of the request.
"""

from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.money import HUNDRED, dec
from app.models import (
    AgentCashHandover,
    ApprovalStatus,
    CashEntry,
    CashEntryLine,
    CashReceiptCorrection,
    PaymentApproval,
    PayoutAllocation,
    ProjectVendor,
    ProjectVendorService,
    User,
    Vendor,
    VendorInvoice,
    VendorInvoiceLine,
)
from app.models.cash import CASH_IN
from app.services.audit import log_action
from app.services.locks import assert_not_finalized, lock_projects, lock_rows, projects_of_entry

ALREADY_VOIDED = "This cash entry is already voided."
ONLY_VOIDED = "Only a voided entry can be replaced."
ALREADY_REPLACED = "That entry has already been replaced."
SAME_DIRECTION = "A replacement must be the same kind of entry as the one it replaces."
NO_DELETE = "Cash entries cannot be deleted. Void it with a reason."
NOT_OLDER = "Only an older receipt without a gross amount can be corrected. Void and replace it instead."
NOT_IN_FLOW = "Only a receipt from a vendor in the cash settlement flow can be corrected. Other vendors keep the fee recorded."

_SIX = Decimal("0.000001")
# A payout counts as paid only once it is released; Payment Ready is still only approved.
PAID_STATUSES = (ApprovalStatus.PAYMENT_RELEASED, ApprovalStatus.PAYMENT_VERIFIED)
GROSS_TOLERANCE = Decimal("0.000001")
CAP_TOLERANCE = Decimal("0.005")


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


def gross_from_received(received: Decimal, cash_agent_rate: Decimal) -> Decimal:
    """What the vendor handed over, given what arrived after the agent kept its rate of the gross."""
    return (received * HUNDRED / (HUNDRED - cash_agent_rate)).quantize(_SIX, rounding=ROUND_HALF_UP)


def paid_to_vendor_on_code(db: Session, assignment_id: int) -> Decimal:
    """Payout allocations on the code's bill lines whose payout is released. Never joins approval actions."""
    amounts = (
        db.query(PayoutAllocation.amount)
        .join(VendorInvoiceLine, PayoutAllocation.line_id == VendorInvoiceLine.id)
        .join(PaymentApproval, PayoutAllocation.approval_id == PaymentApproval.id)
        .filter(VendorInvoiceLine.assignment_id == assignment_id, PaymentApproval.status.in_(PAID_STATUSES))
        .all()
    )
    return sum((dec(a) for (a,) in amounts), Decimal(0))


def payable_and_commission_on_code(db: Session, assignment_id: int) -> tuple[Decimal, Decimal]:
    """What the vendor's bills charge on the code with GST and after TDS, and the vendor's commission on it.

    Each bill line takes its share of the bill: line amount / bill amount. So a bill of 116 net payable
    with a 1.4 commission on one code gives (116, 1.4): 114.6 is to come back, paid or not.
    """
    rows = (
        db.query(VendorInvoiceLine.amount, VendorInvoice.invoice_amount, VendorInvoice.net_payable, VendorInvoice.commission_amount)
        .join(VendorInvoice, VendorInvoiceLine.vendor_invoice_id == VendorInvoice.id)
        .filter(VendorInvoiceLine.assignment_id == assignment_id)
        .all()
    )
    payable = commission = Decimal(0)
    for line_amount, bill_amount, net_payable, bill_commission in rows:
        if not bill_amount:
            continue
        share = dec(line_amount) / dec(bill_amount)
        payable += share * dec(net_payable)
        commission += share * dec(bill_commission or 0)
    cents = Decimal("0.01")
    return payable.quantize(cents, rounding=ROUND_HALF_UP), commission.quantize(cents, rounding=ROUND_HALF_UP)


def payable_less_commission_on_code(db: Session, assignment_id: int) -> Decimal:
    payable, commission = payable_and_commission_on_code(db, assignment_id)
    return payable - commission


def receipts_with_commission_on_code(db: Session, assignment_id: int) -> Decimal:
    """Cash received on the code plus the agent's commission on it: each live receipt's gross shared by
    line amount. A receipt recorded before gross existed counts at its amount."""
    rows = (
        db.query(CashEntryLine.amount, CashEntry.amount, CashEntry.gross_amount)
        .join(CashEntry, CashEntryLine.entry_id == CashEntry.id)
        .filter(CashEntryLine.assignment_id == assignment_id, CashEntry.direction == CASH_IN, _active())
        .all()
    )
    total = Decimal(0)
    for line_amount, entry_amount, gross in rows:
        if gross is None or not entry_amount:
            total += dec(line_amount)
        else:
            total += Decimal(gross) * dec(line_amount) / dec(entry_amount)
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def gross_received_on_code(db: Session, assignment_id: int) -> Decimal:
    """Gross already handed back on the code: each live receipt's gross shared by line amount."""
    rows = (
        db.query(CashEntryLine.amount, CashEntry.amount, CashEntry.gross_amount)
        .join(CashEntry, CashEntryLine.entry_id == CashEntry.id)
        .filter(CashEntryLine.assignment_id == assignment_id, CashEntry.direction == CASH_IN, _active())
        .all()
    )
    total = Decimal(0)
    for line_amount, entry_amount, gross in rows:
        if gross is None or not entry_amount:
            continue
        total += Decimal(gross) * dec(line_amount) / dec(entry_amount)
    return total


def codes_needing_reconciliation(db: Session, assignment_ids: list[int]) -> set[int]:
    """Codes of vendors in the flow that carry a live receipt recorded before gross existed."""
    if not assignment_ids:
        return set()
    rows = (
        db.query(CashEntryLine.assignment_id)
        .join(CashEntry, CashEntryLine.entry_id == CashEntry.id)
        .join(Vendor, CashEntry.vendor_id == Vendor.id)
        .filter(CashEntryLine.assignment_id.in_(assignment_ids), CashEntry.direction == CASH_IN, _active(),
                CashEntry.gross_amount.is_(None), Vendor.bill_share_rate.is_not(None))
        .distinct()
        .all()
    )
    return {r[0] for r in rows}


def check_receipt_caps(db: Session, shares: dict[int, Decimal], gross: Decimal, amount: Decimal,
                       by_id: dict[int, ProjectVendorService]) -> None:
    """Vendors in the flow only. Call with the projects and UPS code rows already locked."""
    blocked = codes_needing_reconciliation(db, list(shares))
    if blocked:
        names = ", ".join(sorted(by_id[a].code for a in blocked))
        raise HTTPException(400, f"{names} has older cash receipts without a gross amount. "
                                 "Finance must correct them first.")
    for assignment_id, share in shares.items():
        gross_share = gross * share / amount
        paid = paid_to_vendor_on_code(db, assignment_id)
        before = gross_received_on_code(db, assignment_id)
        if before + gross_share > paid + CAP_TOLERANCE:
            left = max(paid - before, Decimal(0))
            raise HTTPException(400, f"{by_id[assignment_id].code}: the vendor was paid ₹{paid:,.2f}; ₹{before:,.2f} "
                                     f"has come back already and this adds ₹{gross_share:,.2f} (₹{left:,.2f} left).")


def correct_older_receipt(db: Session, entry_id: int, gross: Decimal, fee: Decimal, reason: str, user: User) -> CashEntry:
    entry = db.get(CashEntry, entry_id)
    if entry is None:
        raise HTTPException(404, "Cash entry not found")
    project_ids = projects_of_entry(db, entry)
    lock_projects(db, project_ids)
    (entry,) = lock_rows(db, CashEntry, [entry_id])
    assert_not_finalized(db, project_ids)
    if entry.is_voided:
        raise HTTPException(400, ALREADY_VOIDED)
    if entry.direction != CASH_IN or entry.gross_amount is not None:
        raise HTTPException(400, NOT_OLDER)
    if entry.vendor is None or not entry.vendor.in_cash_settlement:
        raise HTTPException(400, NOT_IN_FLOW)
    received = dec(entry.amount)
    if abs(gross - (received + fee)) > GROSS_TOLERANCE:
        raise HTTPException(400, f"Gross must equal the cash received (₹{received:,.2f}) plus the fee.")
    old_fee = dec(entry.commission_amount)
    db.add(CashReceiptCorrection(cash_entry_id=entry.id, old_gross_amount=None, new_gross_amount=gross,
                                 old_commission_amount=old_fee, new_commission_amount=fee, reason=reason,
                                 corrected_by_id=user.id))
    entry.gross_amount = gross
    entry.commission_amount = float(fee)
    log_action(db, user, "Corrected older cash receipt", "CashEntry", entry.id,
               f"#{entry.id} gross none -> {gross}, fee {old_fee} -> {fee}: {reason}")
    return entry
