"""Payout sign-off in stages, by amount (GST included), following the approval table:

    Amount                      Stages, in order (the last one is the final approver)
    Up to Rs 1 lakh             OM
    Above 1 lakh to 10 lakh     OM, CM
    Above 10 lakh to 50 lakh    OM, CM, Head of Finance
    Above 50 lakh to 1 crore    OM, CM, Head of Finance, CFO
    Above 1 crore               OM, CM, Head of Finance, CFO, Admin

OM is the COORDINATOR role, CM the COMPLIANCE_MANAGER, Head of Finance the FINANCE_MANAGER
and Admin the ADMIN_CEO. Payouts submitted before this table (``approval_scheme`` 1) finish on
the old chain: Head of Finance, then CFO, then the CEO from Rs 10 lakh.

Stages go strictly in order, each only by its role, and one person signs at most one
stage of a payout. Whoever raised the payout cannot sign any stage of it (maker-checker; on the
old chain, only its Head of Finance stage). Each sign-off is an insert-only ``PayoutStageApproval``
row plus an ``ApprovalAction`` and an audit entry. Rejection at any stage sends the payout back to be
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

# Old chain (approval_scheme 1): from this amount (GST included) the CEO signs off as well.
CEO_SIGNOFF_THRESHOLD = Decimal("1000000")  # Rs 10,00,000

# Which approval table a round follows.
SCHEME_OLD_CHAIN = 1
SCHEME_APPROVAL_TABLE = 2
CURRENT_SCHEME = SCHEME_APPROVAL_TABLE

# The approval table's bands: up to each limit (inclusive), this many stages of TABLE_ORDER.
LAKH = Decimal("100000")
CRORE = Decimal("10000000")

# Round 0: never submitted under staged approvals.
LEGACY_ROUND = 0

STAGE_OM = "om"
STAGE_CM = "cm"
STAGE_HEAD_OF_FINANCE = "head_of_finance"
STAGE_CFO = "cfo"
STAGE_CEO = "ceo"

# What the chain shows for each stage.
STATE_DONE = "done"
STATE_WAITING = "waiting"
STATE_REJECTED = "rejected"
STATE_PENDING = "pending"

RESUBMITTABLE = {
    ApprovalStatus.DRAFT, ApprovalStatus.OM_REJECTED, ApprovalStatus.CM_REJECTED, ApprovalStatus.HOF_REJECTED,
    ApprovalStatus.CFO_REJECTED, ApprovalStatus.CEO_REJECTED,
}


@dataclass(frozen=True)
class Stage:
    key: str
    label: str
    role: UserRole
    waiting: ApprovalStatus
    rejected: ApprovalStatus


STAGES: dict[str, Stage] = {
    STAGE_OM: Stage(STAGE_OM, "OM", UserRole.COORDINATOR, ApprovalStatus.SUBMITTED_OM, ApprovalStatus.OM_REJECTED),
    STAGE_CM: Stage(STAGE_CM, "CM", UserRole.COMPLIANCE_MANAGER, ApprovalStatus.SUBMITTED_CM,
                    ApprovalStatus.CM_REJECTED),
    STAGE_HEAD_OF_FINANCE: Stage(STAGE_HEAD_OF_FINANCE, "Head of Finance", UserRole.FINANCE_MANAGER,
                                 ApprovalStatus.SUBMITTED_HOF, ApprovalStatus.HOF_REJECTED),
    STAGE_CFO: Stage(STAGE_CFO, "CFO", UserRole.CFO, ApprovalStatus.SUBMITTED_CFO, ApprovalStatus.CFO_REJECTED),
    STAGE_CEO: Stage(STAGE_CEO, "Admin", UserRole.ADMIN_CEO, ApprovalStatus.SUBMITTED_CEO, ApprovalStatus.CEO_REJECTED),
}
TABLE_ORDER = (STAGE_OM, STAGE_CM, STAGE_HEAD_OF_FINANCE, STAGE_CFO, STAGE_CEO)
# (upper limit inclusive, stages needed); above the last limit every stage signs.
TABLE_BANDS = ((LAKH, 1), (10 * LAKH, 2), (50 * LAKH, 3), (CRORE, 4))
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


def required_stages(amount: float | Decimal, scheme: int = CURRENT_SCHEME) -> tuple[str, ...]:
    """The stages a payout of ``amount`` goes through, in order, under ``scheme``."""
    money = to_money(amount)
    if scheme == SCHEME_OLD_CHAIN:
        if money >= CEO_SIGNOFF_THRESHOLD:
            return (STAGE_HEAD_OF_FINANCE, STAGE_CFO, STAGE_CEO)
        return (STAGE_HEAD_OF_FINANCE, STAGE_CFO)
    for limit, count in TABLE_BANDS:
        if money <= limit:
            return TABLE_ORDER[:count]
    return TABLE_ORDER


def _is_legacy_waiting(approval: PaymentApproval) -> bool:
    return approval.approval_round == LEGACY_ROUND and approval.status == ApprovalStatus.SUBMITTED_CEO


def _plan(approval: PaymentApproval) -> tuple[str, ...]:
    if approval.approval_round == LEGACY_ROUND and (_is_legacy_waiting(approval) or _signoffs(approval)):
        return LEGACY_PLAN
    # A draft has no round yet: it will follow the current table when submitted.
    scheme = CURRENT_SCHEME if approval.status == ApprovalStatus.DRAFT else approval.approval_scheme
    return required_stages(approval.amount, scheme)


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
    approval.approval_scheme = CURRENT_SCHEME
    first = STAGES[required_stages(approval.amount)[0]]
    approval.status = first.waiting
    _record(db, approval, user, first.waiting.value, None)


def _current_stage(approval: PaymentApproval) -> tuple[Stage, tuple[str, ...]]:
    stage = STAGE_WAITING_ON.get(approval.status)
    plan = _plan(approval)
    if stage is None or stage.key not in plan:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This payout is not waiting for approval")
    return stage, plan


def raised_by(approval: PaymentApproval, user: User) -> bool:
    """Whether ``user`` raised the payout."""
    return approval.requested_by_id is not None and approval.requested_by_id == user.id


def barred_as_maker(approval: PaymentApproval, stage_key: str, user: User) -> bool:
    """Maker-checker: whoever raised the payout signs none of its stages. A payout still on the
    old chain keeps that chain's rule, under which only its Head of Finance stage is barred."""
    if not raised_by(approval, user):
        return False
    return approval.approval_scheme != SCHEME_OLD_CHAIN or stage_key == STAGE_HEAD_OF_FINANCE


def _assert_may_sign(approval: PaymentApproval, stage: Stage, plan: tuple[str, ...], user: User) -> None:
    if user.role != stage.role:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"This payout is waiting for the {stage.label}")
    if barred_as_maker(approval, stage.key, user):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"You raised this payout, so a different {stage.label} must approve it (maker-checker).",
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
