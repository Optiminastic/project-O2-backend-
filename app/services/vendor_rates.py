"""Which vendors are in the cash settlement flow, and the rule that keeps their deductions single.

The 99% bill share already contains everything Optiminastic keeps from the vendor, so a vendor
in the flow carries no Optiminastic commission (commission_rate must be 0).
"""

from decimal import Decimal

from fastapi import HTTPException

from app.models import Vendor

DEFAULT_BILL_SHARE = Decimal("99")
DEFAULT_CASH_RETURN_FEE = Decimal("1.4")
BOTH_OR_NEITHER = "Set both the bill share and the cash return fee, or neither."
COMMISSION_NOT_ALLOWED = "This vendor is paid by bill share. Set Optiminastic keeps on payout to 0."


def apply_rates(vendor: Vendor, bill_share_rate: Decimal | None, cash_return_fee_rate: Decimal | None,
                commission_rate: float) -> None:
    if (bill_share_rate is None) != (cash_return_fee_rate is None):
        raise HTTPException(400, BOTH_OR_NEITHER)
    if bill_share_rate is not None and commission_rate:
        raise HTTPException(400, COMMISSION_NOT_ALLOWED)
    vendor.bill_share_rate = bill_share_rate
    vendor.cash_return_fee_rate = cash_return_fee_rate


def assert_bill_commission_allowed(vendor: Vendor, commission_rate: float) -> None:
    if vendor.in_cash_settlement and commission_rate:
        raise HTTPException(400, COMMISSION_NOT_ALLOWED)
