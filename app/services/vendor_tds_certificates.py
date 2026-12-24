"""The Form 16A we issue each vendor, checked against the TDS on their bills.

We deduct TDS from vendor bills, deposit it every month, and each quarter download from TRACES
a Form 16A per vendor showing what we deposited against their PAN. Finance uploads it here with
the TDS it shows; the app compares that with the TDS on the vendor's bills dated in the quarter:

* matched: the two agree (within a rupee);
* short: the certificate shows less, so some TDS we deducted is not on it (not yet deposited);
* excess: the certificate shows more than our bills record, so a bill is missing its TDS.

Then it can be emailed to the vendor, who needs it to claim the credit.
"""

from dataclasses import dataclass
from enum import Enum
from xml.sax.saxutils import escape

from sqlalchemy.orm import Session

from app.config import settings
from app.core.period import Period
from app.models import VendorInvoice, VendorTdsCertificate
from app.services.client_tds_certificates import quarter_period, status_of
from app.services.email import send_email, smtp_configured


@dataclass(frozen=True)
class Comparison:
    recorded_tds: float
    bills: int

    def status(self, certificate_tds: float) -> str:
        return status_of(certificate_tds, self.recorded_tds)


def bills_with_tds(db: Session, vendor_id: int, period: Period) -> list[VendorInvoice]:
    """The vendor's bills dated in the period that had TDS deducted."""
    return (
        db.query(VendorInvoice)
        .filter(VendorInvoice.vendor_id == vendor_id, VendorInvoice.tds_amount > 0,
                period.dates(VendorInvoice.invoice_date))
        .all()
    )


def compare(db: Session, certificates: list[VendorTdsCertificate]) -> dict[int, Comparison]:
    """What the bills record for each certificate's vendor and quarter (one query per vendor)."""
    out: dict[int, Comparison] = {}
    by_vendor: dict[int, list[VendorTdsCertificate]] = {}
    for cert in certificates:
        by_vendor.setdefault(cert.vendor_id, []).append(cert)
    for vendor_id, certs in by_vendor.items():
        periods = {c.id: quarter_period(c.financial_year, c.quarter) for c in certs}
        first = min(p.start for p in periods.values())
        last = max(p.end for p in periods.values())
        rows = bills_with_tds(db, vendor_id, Period(start=first, end=last))
        for cert in certs:
            inside = [b for b in rows if periods[cert.id].contains(b.invoice_date)]
            out[cert.id] = Comparison(recorded_tds=round(sum(b.tds_amount for b in inside), 2), bills=len(inside))
    return out


class Delivery(str, Enum):
    """What happened to a Form 16A email."""

    SENT = "sent"
    NOT_SET_UP = "not_set_up"  # no SMTP settings, so nothing was tried
    FAILED = "failed"  # SMTP is set up but the send failed


def send_to_vendor(cert: VendorTdsCertificate, content: bytes, mime: str) -> Delivery:
    """Email the certificate to the vendor, and say whether it went out."""
    vendor = cert.vendor
    sender = settings.company_legal_name or "Optiminastic"
    quarter = f"Q{cert.quarter} {cert.financial_year}"
    subject = f"Form 16A for {quarter} from {sender}"
    text = (
        f"Dear {vendor.business_name},\n\n"
        f"Please find attached Form 16A {cert.certificate_number} for {quarter}, for the TDS we deducted "
        f"from your invoices and deposited against your PAN. You can use it to claim the credit.\n\n{sender}"
    )
    e = escape
    html = f"""\
<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:520px;margin:0 auto;color:#111">
  <h2 style="font-weight:600;margin:0 0 4px">Form 16A for {e(quarter)}</h2>
  <p style="color:#555;margin:0 0 20px">From {e(sender)}</p>
  <p>Dear {e(vendor.business_name)},</p>
  <p>Please find attached Form 16A <strong>{e(cert.certificate_number)}</strong> for {e(quarter)}, for the TDS we
  deducted from your invoices and deposited against your PAN. You can use it to claim the credit.</p>
  <p>{e(sender)}</p>
</div>"""
    sent = send_email(to_email=vendor.email, subject=subject, text=text, html=html,
                      attachments=[(cert.file_name, content, mime)])
    if sent:
        return Delivery.SENT
    return Delivery.FAILED if smtp_configured() else Delivery.NOT_SET_UP
