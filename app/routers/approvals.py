from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import get_db
from app.core.deps import require_roles
from app.core.rbac import APPROVALS_VIEW_ROLES, PAYOUT_RAISE_ROLES, RELEASE_ROLES
from app.models import PaymentApproval, User, UserRole, ApprovalStatus, Vendor, VendorInvoice
from app.schemas.misc import (
    ApprovalCreate, ApprovalOut, ApprovalDetail, ApprovalDecision, PaymentRelease, VendorPayoutCreate,
)
from app.services import vendor_payouts
from app.services.group_companies import assert_visible, visible_payouts
from app.services import approval as approval_svc
from app.services.audit import log_action
from app.core.period import Period, month_period

router = APIRouter(prefix="/approvals", tags=["approvals"])


@router.get("", response_model=list[ApprovalOut])
def list_approvals(
    status: ApprovalStatus | None = None,
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*APPROVALS_VIEW_ROLES)),
):
    q = visible_payouts(db.query(PaymentApproval), user)
    if period:
        q = q.filter(period.timestamps(PaymentApproval.created_at))
    if status:
        q = q.filter(PaymentApproval.status == status)
    return q.order_by(PaymentApproval.created_at.desc()).all()


@router.post("", response_model=ApprovalDetail, status_code=201)
def create_approval(
    payload: ApprovalCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*PAYOUT_RAISE_ROLES)),
):
    if payload.vendor_invoice_id is not None:
        bill = db.get(VendorInvoice, payload.vendor_invoice_id)
        if bill is None:
            raise HTTPException(404, "Vendor invoice not found")
        if not bill.vendor.is_verified:
            raise HTTPException(400, f"{bill.vendor.business_name} is not verified yet. Verify the vendor before paying it.")
    approval = PaymentApproval(**payload.model_dump(), requested_by_id=user.id)
    if not approval.net_payable:
        approval.net_payable = approval.amount - approval.tax_deductions
    db.add(approval)
    db.flush()
    log_action(db, user, "Created payment approval request", "PaymentApproval", approval.id, approval.payee_name)
    db.commit()
    db.refresh(approval)
    return approval


@router.post("/vendor-payout", response_model=ApprovalDetail, status_code=201)
def create_vendor_payout(
    payload: VendorPayoutCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*PAYOUT_RAISE_ROLES)),
):
    """An outward payment to a vendor for some of its bills.

    It cannot be more than those bills still owe. It is divided equally across their
    service lines (UPS codes), or paid oldest bill first, as ``split`` says. It then
    goes for sign-off like any payout.
    """
    vendor = assert_visible(db.get(Vendor, payload.vendor_id), user)
    approval = vendor_payouts.create_vendor_payout(
        db, user, vendor, payload.vendor_invoice_ids, payload.amount, payload.purpose, payload.bank_details,
        split=payload.split,
    )
    db.flush()
    log_action(db, user, "Created vendor payout request", "PaymentApproval", approval.id,
               f"{vendor.business_name}: {payload.amount:,.2f}")
    db.commit()
    db.refresh(approval)
    return approval


@router.get("/{approval_id}", response_model=ApprovalDetail)
def get_approval(approval_id: int, db: Session = Depends(get_db), user: User = Depends(require_roles(*APPROVALS_VIEW_ROLES))):
    return _get(db, approval_id, user)


def _get(db: Session, approval_id: int, user: User, lock: bool = False) -> PaymentApproval:
    q = visible_payouts(db.query(PaymentApproval), user).filter(PaymentApproval.id == approval_id)
    if lock:
        # Two approvers acting at once: the second waits, then sees the first one's stage.
        q = q.populate_existing().with_for_update(of=PaymentApproval)
    approval = q.first()
    if not approval:
        raise HTTPException(404, "Approval not found")
    return approval


@router.post("/{approval_id}/submit", response_model=ApprovalDetail)
def submit(approval_id: int, db: Session = Depends(get_db), user: User = Depends(require_roles(*PAYOUT_RAISE_ROLES))):
    approval = _get(db, approval_id, user, lock=True)
    vendor_payouts.assert_still_within_due(db, approval)
    approval_svc.submit_for_approval(db, approval, user)
    db.commit()
    db.refresh(approval)
    return approval


@router.post("/{approval_id}/decide", response_model=ApprovalDetail)
def decide(
    approval_id: int,
    decision: ApprovalDecision,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*approval_svc.APPROVER_ROLES)),
):
    """Approve or reject the stage the payout is waiting on, as that stage's role."""
    return _decide(db, approval_id, user, decision)


@router.post("/{approval_id}/ceo", response_model=ApprovalDetail)
def ceo_decision(
    approval_id: int,
    decision: ApprovalDecision,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.ADMIN_CEO)),
):
    """The CEO's stage. Kept for older clients: the same as /decide for the CEO."""
    return _decide(db, approval_id, user, decision)


def _decide(db: Session, approval_id: int, user: User, decision: ApprovalDecision) -> PaymentApproval:
    approval = _get(db, approval_id, user, lock=True)
    approval_svc.decide(db, approval, user, decision.approve, decision.comment)
    db.commit()
    db.refresh(approval)
    return approval


@router.post("/{approval_id}/release", response_model=ApprovalDetail)
def release(
    approval_id: int,
    payload: PaymentRelease,
    db: Session = Depends(get_db),
    # The OM or Head of Finance marks the payout paid, with its bank reference if they have it.
    user: User = Depends(require_roles(*RELEASE_ROLES)),
):
    approval = _get(db, approval_id, user, lock=True)
    approval_svc.release_payment(db, approval, user, payload.payment_reference)
    db.flush()
    vendor_payouts.refresh_bill_status(db, approval)
    db.commit()
    db.refresh(approval)
    return approval
