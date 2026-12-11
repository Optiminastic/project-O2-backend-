"""Payout sign-off in stages, by amount (GST included).

* Under Rs 10 lakh: the Head of Finance (the FINANCE_MANAGER role), then the CFO.
* Rs 10 lakh and over: the Head of Finance, then the CFO, then the CEO.

Stages go strictly in order, each only by its role, and one person signs at most one
stage of a payout. Whoever raised the payout cannot sign its Head of Finance stage
(maker-checker). Each sign-off is an insert-only ``PayoutStageApproval`` row plus an
``ApprovalAction`` and an audit entry. Rejection at any stage sends the payout back to be
resubmitted, which starts a new round from the first stage. After the last stage the payout
is Payment Ready, exactly as after the single CEO sign-off it replaces.

Payouts already waiting for the CEO under the old single sign-off (status Submitted for
CEO Approval, ``approval_round`` 0) stay approvable by the CEO alone.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models import ApprovalAction, ApprovalStatus, PaymentApproval, PayoutStageApproval, User, UserRole
from app.services.audit import log_action

# From this amount (GST included) the CEO signs off as well.
CEO_SIGNOFF_THRESHOLD = Decimal("1000000")  # Rs 10,00,000

# Round 0: never submitted under staged approvals.
LEGACY_ROUND = 0

STAGE_HEAD_OF_FINANCE = "head_of_finance"
STAGE_CFO = "cfo"
STAGE_CEO = "ceo"

# What the chain shows for each stage.
STATE_DONE = "done"
STATE_WAITING = "waiting"
STATE_REJECTED = "rejected"
STATE_PENDING = "pending"

RESUBMITTABLE = {
    ApprovalStatus.DRAFT, ApprovalStatus.HOF_REJECTED, ApprovalStatus.CFO_REJECTED, ApprovalStatus.CEO_REJECTED,
}


@dataclass(frozen=True)
class Stage:
    key: str
    label: str
    role: UserRole
    waiting: ApprovalStatus
    rejected: ApprovalStatus


STAGES: dict[str, Stage] = {
    STAGE_HEAD_OF_FINANCE: Stage(STAGE_HEAD_OF_FINANCE, "Head of Finance", UserRole.FINANCE_MANAGER,
                                 ApprovalStatus.SUBMITTED_HOF, ApprovalStatus.HOF_REJECTED),
    STAGE_CFO: Stage(STAGE_CFO, "CFO", UserRole.CFO, ApprovalStatus.SUBMITTED_CFO, ApprovalStatus.CFO_REJECTED),
    STAGE_CEO: Stage(STAGE_CEO, "CEO", UserRole.ADMIN_CEO, ApprovalStatus.SUBMITTED_CEO, ApprovalStatus.CEO_REJECTED),
}
STAGE_WAITING_ON = {stage.waiting: stage for stage in STAGES.values()}
APPROVER_ROLES = tuple(stage.role for stage in STAGES.values())
LEGACY_PLAN = (STAGE_CEO,)


@dataclass(frozen=True)
class StageView:
    """One stage of a payout's chain, for the API."""

    key: str
    label: str
    role: str
    state: str
    approver_id: int | None = None
    approver_name: str | None = None
    approved_at: datetime | None = None


def to_money(amount: float | Decimal) -> Decimal:
    # Through str, so a float column value is read as the rupees it shows, not its binary expansion.
    return amount if isinstance(amount, Decimal) else Decimal(str(amount))


def required_stages(amount: float | Decimal) -> tuple[str, ...]:
    if to_money(amount) >= CEO_SIGNOFF_THRESHOLD:
        return (STAGE_HEAD_OF_FINANCE, STAGE_CFO, STAGE_CEO)
    return (STAGE_HEAD_OF_FINANCE, STAGE_CFO)


def _is_legacy_waiting(approval: PaymentApproval) -> bool:
    return approval.approval_round == LEGACY_ROUND and approval.status == ApprovalStatus.SUBMITTED_CEO


def _plan(approval: PaymentApproval) -> tuple[str, ...]:
    if approval.approval_round == LEGACY_ROUND and (_is_legacy_waiting(approval) or _signoffs(approval)):
        return LEGACY_PLAN
    return required_stages(approval.amount)


def _signoffs(approval: PaymentApproval) -> dict[str, PayoutStageApproval]:
    """This round's sign-offs, by stage."""
    return {row.stage: row for row in approval.stage_approvals if row.round == approval.approval_round}


def stage_chain(approval: PaymentApproval) -> list[StageView]:
    """Every stage the payout goes through, and which are done, waiting or still to come.

    Empty for a payout approved under the old single sign-off: its history is in its actions.
    """
    signed = _signoffs(approval)
    if approval.approval_round == LEGACY_ROUND and not signed and not _is_legacy_waiting(approval) \
            and approval.status not in RESUBMITTABLE:
        return []
    chain = []
    for key in _plan(approval):
        stage = STAGES[key]
        row = signed.get(key)
        if row is not None:
            chain.append(StageView(key, stage.label, stage.role.value, STATE_DONE, row.user_id, row.approver_name,
                                   row.created_at))
        elif approval.status == stage.waiting:
            chain.append(StageView(key, stage.label, stage.role.value, STATE_WAITING))
        elif approval.status == stage.rejected and approval.approval_round != LEGACY_ROUND:
            chain.append(StageView(key, stage.label, stage.role.value, STATE_REJECTED))
        else:
            chain.append(StageView(key, stage.label, stage.role.value, STATE_PENDING))
    return chain


def _record(db: Session, approval: PaymentApproval, user: User, decision: str, comments: str | None):
    db.add(
        ApprovalAction(
            approval_id=approval.id,
            approver_name=user.name,
            approver_role=user.role.value,
            decision=decision,
            comments=comments,
        )
    )


def submit_for_approval(db: Session, approval: PaymentApproval, user: User) -> None:
    """Start a new round at the first stage."""
    if approval.status not in RESUBMITTABLE:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Cannot submit from status '{approval.status.value}'")
    approval.approval_round += 1
    first = STAGES[required_stages(approval.amount)[0]]
    approval.status = first.waiting
    _record(db, approval, user, first.waiting.value, None)


def _current_stage(approval: PaymentApproval) -> tuple[Stage, tuple[str, ...]]:
    stage = STAGE_WAITING_ON.get(approval.status)
    plan = _plan(approval)
    if stage is None or stage.key not in plan:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This payout is not waiting for approval")
    return stage, plan


def _assert_may_sign(approval: PaymentApproval, stage: Stage, plan: tuple[str, ...], user: User) -> None:
    if user.role != stage.role:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"This payout is waiting for the {stage.label}")
    if stage.key == STAGE_HEAD_OF_FINANCE and approval.requested_by_id is not None \
            and approval.requested_by_id == user.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "You raised this payout, so a different Head of Finance must approve it (maker-checker).",
        )
    signed = _signoffs(approval)
    earlier = plan[: plan.index(stage.key)]
    if any(key not in signed for key in earlier):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "An earlier stage of this payout is not approved yet")
    if any(row.user_id == user.id for row in signed.values()):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "You already approved an earlier stage of this payout. Another person must approve this stage.",
        )


def decide(db: Session, approval: PaymentApproval, user: User, approve: bool, comment: str | None) -> None:
    """Approve or reject the stage the payout is waiting on. Caller holds a row lock and commits."""
    stage, plan = _current_stage(approval)
    _assert_may_sign(approval, stage, plan, user)
    if stage.key == STAGE_CFO:
        approval.cfo_comment = comment
    elif stage.key == STAGE_CEO:
        approval.ceo_comment = comment

    if not approve:
        approval.status = stage.rejected
        _record(db, approval, user, stage.rejected.value, comment)
        log_action(db, user, f"Rejected payout ({stage.label} stage)", "PaymentApproval", approval.id, comment)
        return

    db.add(PayoutStageApproval(
        approval_id=approval.id, round=approval.approval_round, stage=stage.key, user_id=user.id,
        approver_name=user.name, approver_role=user.role.value, comment=comment,
    ))
    _record(db, approval, user, f"{stage.label} Approved", comment)
    log_action(db, user, f"Approved payout ({stage.label} stage)", "PaymentApproval", approval.id,
               f"{approval.payee_name}: {to_money(approval.amount):,.2f}")
    db.flush()
    db.expire(approval, ["stage_approvals"])

    later = plan[plan.index(stage.key) + 1:]
    if later:
        approval.status = STAGES[later[0]].waiting
        return
    approval.status = ApprovalStatus.PAYMENT_READY
    _record(db, approval, user, "Payment Ready", None)


def release_payment(db: Session, approval: PaymentApproval, user: User, payment_reference: str | None) -> None:
    if approval.status != ApprovalStatus.PAYMENT_READY:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Payment is not ready for release (every approval stage must be done)")
    reference = (payment_reference or "").strip() or None
    approval.payment_reference = reference
    approval.status = ApprovalStatus.PAYMENT_RELEASED
    approval.released_at = datetime.now(timezone.utc)
    _record(db, approval, user, "Payment Released", f"Reference: {reference}" if reference else None)


def mark_verified(db: Session, approval: PaymentApproval, user: User) -> None:
    if approval.status != ApprovalStatus.PAYMENT_RELEASED:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only a released payment can be verified")
    approval.status = ApprovalStatus.PAYMENT_VERIFIED
    _record(db, approval, user, "Payment Verified", None)
