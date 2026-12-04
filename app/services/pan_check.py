"""Vendor PAN check: is the vendor's PAN valid and operative?

TDS is deducted at the higher rate (20%, or the section's rate when that is higher) when the
deductee's PAN is invalid, or inoperative because an individual has not linked it to Aadhaar.
That is the rule formerly in section 206AA. The old non-filer rule (section 206AB) was omitted
from 1 April 2025, so it is not checked.

The PAN is looked up with Sandbox (POST /kyc/pan/search) and the result kept on the vendor for
PAN_CHECK_MAX_AGE, so a busy vendor is not looked up on every invoice. Only the outcome is
kept: the name, contact details and Aadhaar digits Sandbox also returns are thrown away.

When Sandbox is not set up, or the lookup fails, nothing changes: the section's rate applies
and invoices are never held up by an outage.
"""

import logging
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.config import settings
from app.models import Vendor
from app.models.mixins import utcnow
from app.services import sandbox_api
from app.services.identifiers import pan_of_gstin

log = logging.getLogger("app.pan_check")

PAN_OPERATIVE = "operative"
PAN_INOPERATIVE = "inoperative"
PAN_INVALID = "invalid"
# The statuses that mean TDS at the higher rate.
HIGHER_RATE_STATUSES = (PAN_INOPERATIVE, PAN_INVALID)
# TDS rate on a deductee without a valid, operative PAN.
NO_PAN_TDS_RATE = 20.0
# How long a vendor's PAN result is trusted before it is looked up again.
PAN_CHECK_MAX_AGE = timedelta(days=30)

SEARCH_PATH = "/kyc/pan/search"
SEARCH_ENTITY = "in.co.sandbox.kyc.pan_search.request"
SEARCH_REASON = "TDS on vendor payments"
# aadhaar_seeding_status: "y" linked, "n" not linked, "na" not needed (companies, firms and the like).
NOT_LINKED = "n"


def is_configured() -> bool:
    return settings.sandbox_api_mock or sandbox_api.is_configured()


def vendor_pan(vendor: Vendor) -> str | None:
    """The vendor's PAN, or the one inside its GSTIN."""
    if vendor.pan:
        return vendor.pan.strip().upper()
    if vendor.gst_number:
        return pan_of_gstin(vendor.gst_number.strip().upper())
    return None


def status_from_search(data: dict) -> str | None:
    """Operative, inoperative or invalid, from Sandbox's PAN search result; None if unclear."""
    status = str(data.get("status") or "").lower()
    if status == "invalid":
        return PAN_INVALID
    if status != "valid":
        return None
    if str(data.get("aadhaar_seeding_status") or "").lower() == NOT_LINKED:
        return PAN_INOPERATIVE
    return PAN_OPERATIVE


def lookup(pan: str) -> str | None:
    """The PAN's status from Sandbox; None when it cannot be told (not set up, or a failure)."""
    if settings.sandbox_api_mock:
        return PAN_OPERATIVE
    if not sandbox_api.is_configured():
        return None
    payload = {"@entity": SEARCH_ENTITY, "pan": pan, "consent": "y", "reason": SEARCH_REASON}
    try:
        status_code, body = sandbox_api.post(SEARCH_PATH, payload)
    except sandbox_api.SandboxError as exc:
        log.warning("Vendor PAN check skipped: %s", exc)
        return None
    if status_code == 422:
        # Sandbox refuses a PAN that does not fit the format.
        return PAN_INVALID
    data = body.get("data")
    if status_code != 200 or not isinstance(data, dict):
        log.warning("Vendor PAN check skipped: Sandbox answered HTTP %s", status_code)
        return None
    return status_from_search(data)


def _is_fresh(checked_at: datetime | None) -> bool:
    return checked_at is not None and utcnow() - checked_at < PAN_CHECK_MAX_AGE


def check_vendor(db: Session, vendor: Vendor, force: bool = False) -> str | None:
    """The vendor's PAN status, looked up again when older than PAN_CHECK_MAX_AGE (or forced).

    A result is saved on the vendor (the caller commits). On a failed lookup the last known
    status is kept and returned.
    """
    pan = vendor_pan(vendor)
    if not pan or not is_configured():
        return vendor.pan_status
    if not force and _is_fresh(vendor.pan_checked_at):
        return vendor.pan_status
    status = lookup(pan)
    if status is None:
        return vendor.pan_status
    vendor.pan_status = status
    vendor.pan_checked_at = utcnow()
    db.flush()
    return status


def tds_rate_for(section_rate: float, pan_status: str | None) -> float:
    """The TDS rate on a vendor invoice: the section's, raised to 20% for an invalid or inoperative PAN."""
    if section_rate <= 0 or pan_status not in HIGHER_RATE_STATUSES:
        return section_rate
    return max(section_rate, NO_PAN_TDS_RATE)
