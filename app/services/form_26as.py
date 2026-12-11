"""Optiminastic's Form 26AS, matched against the TDS clients kept back from our receipts.

Clients deduct TDS when they pay us and deposit it under their TAN against our PAN. Form 26AS
(Part I) lists, per deductor TAN, what was credited to us, the TDS deducted and the TDS
deposited. The CFO downloads it from TRACES and uploads it here for a quarter; it is read with
Sandbox's OCR API (POST /it/ocr/form-26as/pdf, multipart field ``file``):
https://developer.sandbox.co.in/api-reference/it/ocr/form_26as/endpoints/read_form_26as

Only the documented Part I totals per deductor are used (``tan_of_deductor``,
``name_of_deductor``, ``total_amount_paid_credited``, ``total_tax_deducted``,
``total_tds_deposited``). The per-transaction ``deduction_wise`` rows have no documented
column order, so they are not read.

A 26AS covers the financial year up to the day it is downloaded, so its totals are year to
date. A client is reconciled on the year to the end of the statement's quarter: TDS on our
receipts from 1 April to the quarter's end against the TDS deposited under the client's TAN.
The quarter's own figures are shown too; the 26AS side of those needs the previous quarter's
statement to subtract.

No credentials are used or stored. Only the totals are kept, plus the PDF in storage.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.core.period import Period
from app.models import Client, ClientInvoice, Form26asDeductor, Form26asStatement, Payment
from app.services import sandbox_api
from app.services.client_tds_certificates import quarter_period, status_of

log = logging.getLogger("app.form_26as")

OCR_PATH = "/it/ocr/form-26as/pdf"
PART_I = "Part I"
PDF = "application/pdf"
CENTS = Decimal("0.01")
ZERO = Decimal("0")
# HTTP statuses with which Sandbox says the file itself could not be read.
UNREADABLE_STATUSES = (400, 422)

STATUS_NOT_IN_26AS = "not_in_26as"


class Form26asUnavailable(Exception):
    """Sandbox is not set up or did not answer. The message is safe to show."""


class Form26asUnreadable(Exception):
    """The file was not read as a Form 26AS. The message is safe to show."""


@dataclass(frozen=True)
class Deductor:
    tan: str
    name: str
    amount_paid: Decimal
    tds_deducted: Decimal
    tds_deposited: Decimal


@dataclass(frozen=True)
class ParsedStatement:
    pan: str | None
    financial_year: str | None
    deductors: list[Deductor]


def is_configured() -> bool:
    return settings.sandbox_api_mock or sandbox_api.is_configured()


# ---------- reading the PDF ----------

def amount(value) -> Decimal:
    """A 26AS amount ("1,23,456.00", blank for none) as rupees and paise."""
    text = str(value if value is not None else "").replace(",", "").strip()
    if not text or text == "-":
        return ZERO
    try:
        return Decimal(text).quantize(CENTS)
    except InvalidOperation as exc:
        raise Form26asUnreadable(f"The 26AS has an amount that could not be read: {text[:20]}") from exc


def financial_year_start(value: str | None) -> int | None:
    """The year a 26AS financial year starts ("2026-27", "2026-2027", "FY 2026-27"); None if unclear."""
    digits = "".join(ch if ch.isdigit() else " " for ch in str(value or "")).split()
    return int(digits[0]) if digits and len(digits[0]) == 4 else None


def parse(data: dict) -> ParsedStatement:
    """The Part I totals per deductor from Sandbox's Form 26AS entity."""
    rows = data.get(PART_I)
    if not isinstance(rows, list):
        raise Form26asUnreadable("This file was not read as a Form 26AS (no Part I). Upload the 26AS PDF from TRACES.")
    deductors = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        tan = str(row.get("tan_of_deductor") or "").strip().upper()
        if not tan:
            continue
        deductors.append(Deductor(
            tan=tan,
            name=str(row.get("name_of_deductor") or "").strip()[:200] or tan,
            amount_paid=amount(row.get("total_amount_paid_credited")),
            tds_deducted=amount(row.get("total_tax_deducted")),
            tds_deposited=amount(row.get("total_tds_deposited")),
        ))
    pan = str(data.get("pan") or "").strip().upper() or None
    return ParsedStatement(pan=pan, financial_year=data.get("financial_year") or None, deductors=deductors)


def _mock_answer(financial_year: str) -> tuple[int, dict]:
    """Local demos: a Form 26AS with one deductor, in Sandbox's documented shape."""
    start = int(financial_year[:4])
    return 200, {"code": 200, "timestamp": 0, "transaction_id": "mock", "data": {
        "pan": settings.company_pan, "name": settings.company_legal_name,
        "financial_year": f"{start}-{start + 1}", "assessment_year": f"{start + 1}-{start + 2}",
        PART_I: [{"sr_no": "1", "name_of_deductor": "DEMO TRADERS PRIVATE LIMITED", "tan_of_deductor": "MUMD12345E",
                  "total_amount_paid_credited": "500000.00", "total_tax_deducted": "50000.00",
                  "total_tds_deposited": "50000.00", "deduction_wise": []}],
        "Part II": [], "Part III": [], "Part IV": [], "Part V": [], "Part VI": [],
    }}


def read(content: bytes, filename: str, financial_year: str) -> ParsedStatement:
    """Read a Form 26AS PDF with Sandbox."""
    if not is_configured():
        raise Form26asUnavailable("Reading the 26AS is not set up. Add SANDBOX_API_KEY and SANDBOX_API_SECRET to the API's settings.")
    if settings.sandbox_api_mock:
        status_code, body = _mock_answer(financial_year)
    else:
        try:
            status_code, body = sandbox_api.post_file(OCR_PATH, filename, content, PDF)
        except sandbox_api.SandboxError as exc:
            log.warning("Form 26AS not read: %s", exc)
            raise Form26asUnavailable("Reading the 26AS is unavailable right now. Try again shortly.") from exc
    if status_code in UNREADABLE_STATUSES:
        raise Form26asUnreadable("Sandbox could not read this file as a Form 26AS. Upload the 26AS PDF from TRACES, without a password.")
    data = body.get("data")
    if status_code != 200 or not isinstance(data, dict):
        log.warning("Form 26AS not read: Sandbox answered HTTP %s", status_code)
        raise Form26asUnavailable("Reading the 26AS is unavailable right now. Try again shortly.")
    return parse(data)


def statement_problem(parsed: ParsedStatement, financial_year: str) -> str | None:
    """Why the statement does not belong to us for this year, or None."""
    if parsed.pan and parsed.pan != settings.company_pan.upper():
        return f"This 26AS is for PAN {parsed.pan}, not Optiminastic's PAN {settings.company_pan}."
    start = financial_year_start(parsed.financial_year)
    if start is not None and start != int(financial_year[:4]):
        return f"This 26AS is for financial year {parsed.financial_year}, not {financial_year}."
    return None


# ---------- reconciliation ----------

@dataclass(frozen=True)
class ClientMatch:
    client_id: int
    client_name: str
    tan: str
    receipts_tds: Decimal  # year to the end of the quarter
    deposited_tds: Decimal | None  # None: the TAN is not in the 26AS
    quarter_receipts_tds: Decimal
    quarter_deposited_tds: Decimal | None  # None when the previous quarter's 26AS is not uploaded

    @property
    def difference(self) -> Decimal:
        return (self.deposited_tds or ZERO) - self.receipts_tds

    @property
    def status(self) -> str:
        if self.deposited_tds is None:
            return STATUS_NOT_IN_26AS
        return status_of(self.deposited_tds, self.receipts_tds)


@dataclass(frozen=True)
class ClientWithoutTan:
    client_id: int
    client_name: str
    receipts_tds: Decimal


@dataclass(frozen=True)
class Reconciliation:
    clients: list[ClientMatch]
    unmatched: list[Deductor]  # TANs in the 26AS that are no client's
    without_tan: list[ClientWithoutTan]  # clients with TDS on receipts but no TAN to match


def year_to_quarter(financial_year: str, quarter: int) -> Period:
    return Period(start=quarter_period(financial_year, 1).start, end=quarter_period(financial_year, quarter).end)


def receipts_tds_by_client(db: Session, period: Period) -> dict[int, Decimal]:
    """TDS on each client's receipts paid in the period (one query)."""
    rows = (
        db.query(ClientInvoice.client_id, func.sum(Payment.tds_deducted))
        .join(Payment, Payment.invoice_id == ClientInvoice.id)
        .filter(Payment.tds_deducted > 0, period.dates(Payment.payment_date))
        .group_by(ClientInvoice.client_id)
        .all()
    )
    return {client_id: Decimal(str(total)).quantize(CENTS) for client_id, total in rows}


def deposited_by_tan(deductors: list[Form26asDeductor] | list[Deductor]) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for d in deductors:
        totals[d.tan] = totals.get(d.tan, ZERO) + Decimal(d.tds_deposited)
    return totals


def _previous_deposits(db: Session, statement: Form26asStatement) -> dict[str, Decimal] | None:
    if statement.quarter == 1:
        return {}
    previous = db.query(Form26asStatement).filter_by(
        financial_year=statement.financial_year, quarter=statement.quarter - 1
    ).first()
    return deposited_by_tan(previous.deductors) if previous else None


def reconcile(db: Session, statement: Form26asStatement) -> Reconciliation:
    fy, q = statement.financial_year, statement.quarter
    to_date = receipts_tds_by_client(db, year_to_quarter(fy, q))
    in_quarter = receipts_tds_by_client(db, quarter_period(fy, q))
    deposited = deposited_by_tan(statement.deductors)
    before = _previous_deposits(db, statement)

    # Clients worth a row: TDS on their receipts this year, or their TAN in the 26AS.
    clients = (
        db.query(Client)
        .filter(Client.id.in_(list(to_date) or [-1]) | Client.tan.in_(list(deposited) or [""]))
        .order_by(Client.business_name)
        .all()
    )
    matches, without_tan = [], []
    for client in clients:
        receipts = to_date.get(client.id, ZERO)
        if not client.tan:
            without_tan.append(ClientWithoutTan(client.id, client.business_name, receipts))
            continue
        here = deposited.get(client.tan)
        quarter_deposit = None if here is None or before is None else here - before.get(client.tan, ZERO)
        matches.append(ClientMatch(
            client_id=client.id, client_name=client.business_name, tan=client.tan, receipts_tds=receipts,
            deposited_tds=here, quarter_receipts_tds=in_quarter.get(client.id, ZERO),
            quarter_deposited_tds=quarter_deposit,
        ))
    client_tans = {c.tan for c in clients if c.tan}
    unmatched = [
        Deductor(d.tan, d.name, Decimal(d.amount_paid), Decimal(d.tds_deducted), Decimal(d.tds_deposited))
        for d in statement.deductors if d.tan not in client_tans
    ]
    return Reconciliation(clients=matches, unmatched=unmatched, without_tan=without_tan)
