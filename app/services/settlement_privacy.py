"""What a settlement shows to someone who may not see group companies (app.services.group_companies).

Snapshots stay complete; only the response is masked. Group company bills leave the bill allocation list, and a
blocker or information message naming one of their bills or payouts becomes one generic line, so the blocking
effect stays without the detail.
"""

from sqlalchemy.orm import Session

from app.models import User, Vendor, VendorInvoice
from app.services.group_companies import sees_group_companies
from app.services.settlement_loader import UNLINKED_PAYOUT, paid_approvals_on_bills

RESTRICTED_BILL = "A restricted bill needs reconciliation."
_MESSAGE_LISTS = ("blockers", "information")


def _group_bill_ids(db: Session, bill_ids: list[int]) -> set[int]:
    if not bill_ids:
        return set()
    rows = (db.query(VendorInvoice.id).join(Vendor, VendorInvoice.vendor_id == Vendor.id)
            .filter(VendorInvoice.id.in_(bill_ids), Vendor.is_group_company.is_(True)))
    return {r[0] for r in rows}


def _restricted_messages(db: Session, hidden_rows: list[dict]) -> set[str]:
    """The exact messages the loader writes for these bills: their allocation problems and unlinked payouts."""
    messages = {r["problem"] for r in hidden_rows if r.get("problem")}
    approvals = paid_approvals_on_bills(db, [r["bill_id"] for r in hidden_rows])
    return messages | {UNLINKED_PAYOUT.format(a.id) for a in approvals}


def _masked(messages: list[str], restricted: set[str]) -> list[str]:
    return list(dict.fromkeys(RESTRICTED_BILL if m in restricted else m for m in messages))


def mask_settlement(db: Session, settlement: dict, user: User) -> dict:
    """A copy of a settlement (live or snapshot JSON) as this user may see it; the original is not changed."""
    if sees_group_companies(user):
        return settlement
    rows = settlement.get("bill_allocations") or []
    hidden = _group_bill_ids(db, [r["bill_id"] for r in rows])
    if not hidden:
        return settlement
    restricted = _restricted_messages(db, [r for r in rows if r["bill_id"] in hidden])
    masked = dict(settlement)
    masked["bill_allocations"] = [r for r in rows if r["bill_id"] not in hidden]
    for key in _MESSAGE_LISTS:
        masked[key] = _masked(settlement.get(key) or [], restricted)
    return masked
