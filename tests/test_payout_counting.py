from decimal import Decimal

from app.models import ApprovalAction, ApprovalStatus, PaymentApproval
from app.services.cash_rules import paid_to_vendor_on_code
from tests.settlement_fixtures import code_for, participating_vendor, release_payout


def test_payment_ready_does_not_count(db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    release_payout(db, v, code, 114.84, status=ApprovalStatus.PAYMENT_READY)
    assert paid_to_vendor_on_code(db, code) == Decimal("0")


def test_released_counts_once_and_verified_does_not_add(db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    approval_id = release_payout(db, v, code, 114.84)
    assert paid_to_vendor_on_code(db, code) == Decimal("114.84")
    approval = db.get(PaymentApproval, approval_id)
    approval.status = ApprovalStatus.PAYMENT_VERIFIED
    db.commit()
    assert paid_to_vendor_on_code(db, code) == Decimal("114.84")


def test_two_allocations_on_one_code_each_count_once(db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    release_payout(db, v, code, 114.84, lines=[50.00, 64.84])  # one payout, two allocations adding to 114.84
    assert paid_to_vendor_on_code(db, code) == Decimal("114.84")


def test_rejected_and_earlier_statuses_do_not_count(db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    for status in (ApprovalStatus.DRAFT, ApprovalStatus.SUBMITTED_CFO, ApprovalStatus.CFO_APPROVED,
                   ApprovalStatus.CFO_REJECTED, ApprovalStatus.CEO_APPROVED, ApprovalStatus.CEO_REJECTED):
        release_payout(db, v, code, 10.0, status=status)
    assert paid_to_vendor_on_code(db, code) == Decimal("0")


def test_the_approval_action_history_does_not_multiply(db, client_row):
    """Each status change writes an ApprovalAction row; counting must never join to it."""
    v = participating_vendor(db)
    code = code_for(v, client_row)
    approval_id = release_payout(db, v, code, 114.84)
    for decision in ("Submitted", "CFO Approved", "CEO Approved", "Payment Released", "Payment Verified"):
        db.add(ApprovalAction(approval_id=approval_id, approver_name="Tester", approver_role="CFO", decision=decision))
    db.commit()
    assert paid_to_vendor_on_code(db, code) == Decimal("114.84")
