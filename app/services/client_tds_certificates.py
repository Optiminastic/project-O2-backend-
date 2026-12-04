"""Clients' Form 16A, checked against the TDS on their receipts.

A client deducts TDS when paying us and should deposit it against our PAN, then issue a
Form 16A for each quarter. The certificate is what lets us claim the credit. Finance uploads
it here with the TDS it shows; the app compares that with the TDS recorded on the client's
receipts paid in the quarter:

* matched: the two agree (within a rupee);
* short: the certificate shows less, so the client has not deposited all they kept back;
* excess: the certificate shows more than our receipts record, so a receipt is missing TDS.

Saving a certificate also writes its number and date on each of those receipts, so the
per-receipt TDS register shows them as covered.
"""

from dataclasses import dataclass
from datetime import date

from sqlalchemy.orm import Session

from app.core.period import Period
from app.models import ClientInvoice, ClientTdsCertificate, Payment
from app.services.numbering import FY_START_MONTH

QUARTERS = (1, 2, 3, 4)
MONTHS_PER_QUARTER = 3
MONTHS_PER_YEAR = 12
# Certificate and receipts agree when within a rupee: TDS is rounded on the certificate.
MATCH_TOLERANCE = 1.0

STATUS_MATCHED = "matched"
STATUS_SHORT = "short"
STATUS_EXCESS = "excess"


def quarter_period(financial_year: str, quarter: int) -> Period:
    """The dates of a quarter of a financial year ("2026-27", 1 is April to June)."""
    start_year = int(financial_year[:4])
    month_index = FY_START_MONTH - 1 + (quarter - 1) * MONTHS_PER_QUARTER
    start = date(start_year + month_index // MONTHS_PER_YEAR, month_index % MONTHS_PER_YEAR + 1, 1)
    end_index = month_index + MONTHS_PER_QUARTER
    end = date(start_year + end_index // MONTHS_PER_YEAR, end_index % MONTHS_PER_YEAR + 1, 1)
    return Period(start=start, end=end)


def status_of(certificate_tds: float, recorded_tds: float) -> str:
    difference = certificate_tds - recorded_tds
    if abs(difference) <= MATCH_TOLERANCE:
        return STATUS_MATCHED
    return STATUS_SHORT if difference < 0 else STATUS_EXCESS


def covered_payments(db: Session, client_id: int, period: Period) -> list[Payment]:
    """The client's receipts in the quarter that had TDS deducted."""
    return (
        db.query(Payment)
        .join(ClientInvoice, ClientInvoice.id == Payment.invoice_id)
        .filter(ClientInvoice.client_id == client_id, Payment.tds_deducted > 0, period.dates(Payment.payment_date))
        .all()
    )


@dataclass(frozen=True)
class Comparison:
    recorded_tds: float
    receipts: int

    def status(self, certificate_tds: float) -> str:
        return status_of(certificate_tds, self.recorded_tds)


def compare(db: Session, certificates: list[ClientTdsCertificate]) -> dict[int, Comparison]:
    """What the receipts record for each certificate's client and quarter (one query per client)."""
    out: dict[int, Comparison] = {}
    by_client: dict[int, list[ClientTdsCertificate]] = {}
    for cert in certificates:
        by_client.setdefault(cert.client_id, []).append(cert)
    for client_id, certs in by_client.items():
        periods = {c.id: quarter_period(c.financial_year, c.quarter) for c in certs}
        first = min(p.start for p in periods.values())
        last = max(p.end for p in periods.values())
        rows = covered_payments(db, client_id, Period(start=first, end=last))
        for cert in certs:
            period = periods[cert.id]
            inside = [p for p in rows if period.contains(p.payment_date)]
            out[cert.id] = Comparison(recorded_tds=round(sum(p.tds_deducted for p in inside), 2), receipts=len(inside))
    return out


def mark_receipts(db: Session, cert: ClientTdsCertificate) -> None:
    """Write the certificate on the client's receipts in its quarter."""
    for payment in covered_payments(db, cert.client_id, quarter_period(cert.financial_year, cert.quarter)):
        payment.tds_certificate_number = cert.certificate_number
        payment.tds_certificate_date = cert.certificate_date


def unmark_receipts(db: Session, cert: ClientTdsCertificate) -> None:
    """Clear the certificate from the receipts it was written on."""
    for payment in covered_payments(db, cert.client_id, quarter_period(cert.financial_year, cert.quarter)):
        if payment.tds_certificate_number == cert.certificate_number:
            payment.tds_certificate_number = None
            payment.tds_certificate_date = None
