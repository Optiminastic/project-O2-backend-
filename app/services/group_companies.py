"""Group companies: vendors that are the firm's own sister companies.

Only the CFO and the CEO see or manage them. For everyone else they are left
out of vendor lists, their bills and payments are hidden, and on a project they
show as a restricted row with the cost but no name. The statutory tax
registers stay complete, because GST and TDS returns must include every bill.
"""

from fastapi import HTTPException, status
from sqlalchemy import and_, not_, or_, select
from sqlalchemy.orm import Query

from app.models import PaymentApproval, User, UserRole, Vendor, VendorInvoice
from app.services.approval import STAGES

GROUP_ROLES = frozenset({UserRole.ADMIN_CEO, UserRole.CFO})
# The status a payout has while it waits on each approver who does not see group companies.
STAGE_WAITING_BY_ROLE = {stage.role: stage.waiting for stage in STAGES.values() if stage.role not in GROUP_ROLES}
RESTRICTED_NAME = "Group company (restricted)"


def sees_group_companies(user: User) -> bool:
    return user.role in GROUP_ROLES


def visible_vendors(q: Query, user: User) -> Query:
    """Filter a query over ``Vendor`` to the vendors this user may see."""
    return q if sees_group_companies(user) else q.filter(Vendor.is_group_company.is_(False))


def _is_group_payout():
    """SQL condition: the payout pays a group company, through its vendor or its single bill."""
    group_vendors = select(Vendor.id).where(Vendor.is_group_company.is_(True))
    group_bills = select(VendorInvoice.id).where(VendorInvoice.vendor_id.in_(group_vendors))
    # The NULL guards keep a payout with no vendor or no single bill from reading as unknown.
    return or_(
        and_(PaymentApproval.vendor_id.is_not(None), PaymentApproval.vendor_id.in_(group_vendors)),
        and_(PaymentApproval.vendor_invoice_id.is_not(None), PaymentApproval.vendor_invoice_id.in_(group_bills)),
    )


def visible_payouts(q: Query, user: User) -> Query:
    """Filter a query over ``PaymentApproval`` to the payouts this user may see.

    A payout to a group company is seen by the CFO and CEO. The OM, CM and Head of Finance,
    who sign earlier stages, see it only while it waits on their own stage.
    """
    if sees_group_companies(user):
        return q
    not_group = not_(_is_group_payout())
    own_stage = STAGE_WAITING_BY_ROLE.get(user.role)
    if own_stage is not None:
        return q.filter(or_(not_group, PaymentApproval.status == own_stage))
    return q.filter(not_group)


def assert_visible(vendor: Vendor | None, user: User) -> Vendor:
    """The vendor, or 404 when it does not exist or is a group company this user may not see."""
    if vendor is None or (vendor.is_group_company and not sees_group_companies(user)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Vendor not found")
    return vendor


def assert_may_manage(user: User, is_group_company: bool) -> None:
    """Only the CFO and CEO create, edit or mark a group company."""
    if is_group_company and not sees_group_companies(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the CFO or CEO can manage group company vendors")


def masked_name(vendor: Vendor, user: User) -> str:
    return RESTRICTED_NAME if vendor.is_group_company and not sees_group_companies(user) else vendor.business_name
