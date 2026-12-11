"""GST on purchases: was the vendor's GSTIN active on the invoice date, and is the vendor filing?

Input tax credit on a purchase depends on the supplier. Its GSTIN must be active when it
invoices, and it must report the invoice (GSTR-1) and pay the tax (GSTR-3B). Two of Sandbox's
public GST APIs answer this with the API key alone, without the taxpayer's OTP:

  POST /gst/compliance/public/gstin/search     the registry entry: status, registration and
                                               cancellation dates
  POST /gst/compliance/public/gstrs/track      the returns filed in one financial year
       ?financial_year=FY 2026-27

Docs: https://developer.sandbox.co.in/api-reference/gst/compliance/guides/public/overview

The outcome is a warning saved on the vendor invoice. It never stops an invoice being
recorded: when Sandbox is not set up or does not answer, the check is "unavailable". Only the
outcome is kept; the registry entry and the filing list are neither stored nor logged.
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import NamedTuple

from sqlalchemy.orm import Session

from app.config import settings
from app.models import VendorInvoice
from app.models.mixins import utcnow
from app.services import sandbox_api
from app.services.numbering import business_date

log = logging.getLogger("app.gst_compliance")

SEARCH_PATH = "/gst/compliance/public/gstin/search"
TRACK_PATH = "/gst/compliance/public/gstrs/track"

STATUS_OK = "ok"
STATUS_WARNING = "warning"
STATUS_UNAVAILABLE = "unavailable"

GSTR1 = "GSTR1"
GSTR3B = "GSTR3B"
RETURN_NAMES = {GSTR1: "GSTR-1", GSTR3B: "GSTR-3B"}
RETURN_RISKS = {
    GSTR1: "the invoice may not reach our GSTR-2B",
    GSTR3B: "input tax credit at risk",
}
FILED = "filed"

# GSTR-3B falls due on the 20th of the next month; for quarterly (QRMP) filers on the 22nd or
# 24th after the quarter, by state. The later day is used so no one is flagged early. GSTR-1
# falls due before GSTR-3B, so a period whose GSTR-3B is due has its GSTR-1 due too.
MONTHLY_DUE_DAY = 20
QUARTERLY_DUE_DAY = 24
MONTHS_IN_QUARTER = 3
FY_START_MONTH = 4

REGISTRY_DATE_FORMAT = "%d/%m/%Y"
# Sandbox's registry status values (sts) that mean the GSTIN cannot be used.
INACTIVE_STATUSES = ("cancelled", "suspended", "inactive")
# status_cd "1": found. Error codes Sandbox passes on from the GST portal.
FOUND = "1"
NOT_IN_REGISTRY = "FO8000"
NO_RETURNS_FILED = "RET13510"
INVALID_PATTERN = 422

# Recording a bill waits for the check, so each Sandbox call then gets a short timeout; a slow
# answer leaves the check "unavailable" and the Re-check button runs it with the full timeout.
QUICK_TIMEOUT_SECONDS = 5.0


class ReturnPeriod(NamedTuple):
    """A GST return period: the month, or for a quarterly filer the quarter's last month."""

    year: int
    month: int

    @property
    def code(self) -> str:
        """The period as Sandbox writes it (ret_prd): MMYYYY."""
        return f"{self.month:02d}{self.year}"

    @property
    def label(self) -> str:
        return date(self.year, self.month, 1).strftime("%b %Y")

    @property
    def financial_year(self) -> str:
        """The financial year as Sandbox takes it: 'FY 2026-27'."""
        start = self.year if self.month >= FY_START_MONTH else self.year - 1
        return f"FY {start}-{(start + 1) % 100:02d}"

    def previous(self, quarterly: bool) -> "ReturnPeriod":
        step = MONTHS_IN_QUARTER if quarterly else 1
        index = self.year * 12 + self.month - 1 - step
        return ReturnPeriod(index // 12, index % 12 + 1)

    def gstr3b_due(self, quarterly: bool) -> date:
        year, month = (self.year + 1, 1) if self.month == 12 else (self.year, self.month + 1)
        return date(year, month, QUARTERLY_DUE_DAY if quarterly else MONTHLY_DUE_DAY)


@dataclass(frozen=True)
class GstCheck:
    status: str
    message: str


def is_configured() -> bool:
    return settings.sandbox_api_mock or sandbox_api.is_configured()


# ---------- which periods must be filed by now ----------

def period_of(on: date, quarterly: bool) -> ReturnPeriod:
    if not quarterly:
        return ReturnPeriod(on.year, on.month)
    quarter_end = ((on.month - 1) // MONTHS_IN_QUARTER + 1) * MONTHS_IN_QUARTER
    return ReturnPeriod(on.year, quarter_end)


def latest_due_period(today: date, quarterly: bool) -> ReturnPeriod:
    period = period_of(today, quarterly)
    while period.gstr3b_due(quarterly) >= today:
        period = period.previous(quarterly)
    return period


def due_periods(invoice_date: date, today: date, quarterly: bool) -> list[ReturnPeriod]:
    """The invoice's own period, once its returns are due, and the latest period that is due."""
    latest = latest_due_period(today, quarterly)
    invoice_period = period_of(invoice_date, quarterly)
    return sorted({latest, invoice_period} if invoice_period < latest else {latest})


# ---------- Sandbox ----------

def _mock_answer(path: str, gstin: str, params: dict | None) -> tuple[int, dict]:
    """Local demos: an active GSTIN filing every month, in Sandbox's documented shapes."""
    envelope = {"code": 200, "timestamp": 0, "transaction_id": "mock"}
    if path == SEARCH_PATH:
        return 200, {**envelope, "data": {"status_cd": FOUND, "data": {
            "gstin": gstin, "lgnm": "DEMO TRADERS PRIVATE LIMITED", "tradeNam": "Demo Traders", "sts": "Active",
            "rgdt": "01/07/2017", "cxdt": "", "dty": "Regular", "ctb": "Private Limited Company",
            "lstupdt": "01/04/2024", "nba": ["Supplier of Services"], "adadr": [], "einvoiceStatus": "No",
            "pradr": {"addr": {"pncd": "400069"}, "ntr": "Supplier of Services"},
        }}}
    start = int((params or {}).get("financial_year", "FY 2026-27")[3:7])
    months = [ReturnPeriod(start, m) for m in range(FY_START_MONTH, 13)] + [
        ReturnPeriod(start + 1, m) for m in range(1, FY_START_MONTH)]
    rows = [{"arn": f"AA{gstin[:2]}{p.code}MOCK", "dof": "20-01-2026", "mof": "ONLINE", "ret_prd": p.code,
             "rtntype": kind, "status": "Filed", "valid": "Y"} for p in months for kind in (GSTR1, GSTR3B)]
    return 200, {**envelope, "data": {"data": {"EFiledlist": rows}}}


def _ask(path: str, gstin: str, timeout: float, params: dict | None = None) -> tuple[int, dict]:
    if settings.sandbox_api_mock:
        return _mock_answer(path, gstin, params)
    return sandbox_api.post(path, {"gstin": gstin}, params=params, timeout=timeout)


def _registry_date(value) -> date | None:
    try:
        return datetime.strptime(str(value or "").strip(), REGISTRY_DATE_FORMAT).date()
    except ValueError:
        return None


class _Registry(NamedTuple):
    problems: list[str]
    # The GSTIN is in the registry, so its returns can be tracked.
    registered: bool = True


def _registry_check(gstin: str, invoice_date: date, timeout: float) -> _Registry | None:
    """What is wrong with the GSTIN on the invoice date; None when the registry did not say."""
    status_code, body = _ask(SEARCH_PATH, gstin, timeout)
    if status_code == INVALID_PATTERN:
        return _Registry([f"GSTIN {gstin} is not a valid GSTIN"], registered=False)
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    error = data.get("error") if isinstance(data.get("error"), dict) else {}
    if status_code == 200 and error.get("error_cd") == NOT_IN_REGISTRY:
        return _Registry([f"Vendor GSTIN {gstin} is not in the GST registry"], registered=False)
    entry = data.get("data")
    if status_code != 200 or str(data.get("status_cd")) != FOUND or not isinstance(entry, dict):
        log.warning("Vendor GSTIN search unclear: Sandbox answered HTTP %s", status_code)
        return None

    return _Registry(_registry_problems(entry, invoice_date))


def _registry_problems(entry: dict, invoice_date: date) -> list[str]:
    status = str(entry.get("sts") or "").strip()
    registered, cancelled = _registry_date(entry.get("rgdt")), _registry_date(entry.get("cxdt"))
    if registered and invoice_date < registered:
        return [f"Vendor GSTIN inactive on invoice date (registered from {entry['rgdt']})"]
    if cancelled and invoice_date >= cancelled:
        return [f"Vendor GSTIN inactive on invoice date ({status or 'Cancelled'} from {entry['cxdt']})"]
    if cancelled:
        return [f"Vendor GSTIN is {status or 'Cancelled'} from {entry['cxdt']}, after the invoice date"]
    if status.lower() in INACTIVE_STATUSES:
        return [f"Vendor GSTIN is {status} in the GST registry"]
    return []


def _filed_returns(gstin: str, financial_year: str, timeout: float) -> set[tuple[str, str]] | None:
    """(period, return type) for each return filed in the year; None when unknown."""
    status_code, body = _ask(TRACK_PATH, gstin, timeout, {"financial_year": financial_year})
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    error = data.get("error") if isinstance(data.get("error"), dict) else {}
    if status_code == 200 and error.get("error_code") == NO_RETURNS_FILED:
        return set()
    rows = (data.get("data") or {}).get("EFiledlist") if isinstance(data.get("data"), dict) else None
    if status_code != 200 or not isinstance(rows, list):
        log.warning("Vendor GST return tracking unclear: Sandbox answered HTTP %s", status_code)
        return None
    return {
        (str(row.get("ret_prd")), str(row.get("rtntype")).upper())
        for row in rows
        if isinstance(row, dict) and str(row.get("status") or "").lower() == FILED
    }


def _files_quarterly(filed: set[tuple[str, str]]) -> bool:
    """A quarterly (QRMP) filer: GSTR-3B filed only for quarter-end months, and at least once."""
    months = [int(period[:2]) for period, kind in filed if kind == GSTR3B and period[:2].isdigit()]
    return bool(months) and all(m % MONTHS_IN_QUARTER == 0 for m in months)


class _Returns:
    """The vendor's filed returns, fetched once per financial year."""

    def __init__(self, gstin: str, timeout: float):
        self.gstin = gstin
        self.timeout = timeout
        self.by_year: dict[str, set[tuple[str, str]] | None] = {}

    def filed(self, periods: list[ReturnPeriod]) -> set[tuple[str, str]] | None:
        found: set[tuple[str, str]] = set()
        for year in sorted({p.financial_year for p in periods}):
            if year not in self.by_year:
                self.by_year[year] = _filed_returns(self.gstin, year, self.timeout)
            if self.by_year[year] is None:
                return None
            found |= self.by_year[year]
        return found


def _filing_problems(
    gstin: str, invoice_date: date, today: date, timeout: float
) -> tuple[list[str], list[ReturnPeriod]] | None:
    """Returns not filed for the due periods, and the periods checked; None when unknown."""
    returns = _Returns(gstin, timeout)
    periods = due_periods(invoice_date, today, quarterly=False)
    filed = returns.filed(periods)
    if filed is None:
        return None
    if _files_quarterly(filed):
        periods = due_periods(invoice_date, today, quarterly=True)
        filed = returns.filed(periods)
        if filed is None:
            return None
    problems = [
        f"Vendor has not filed {RETURN_NAMES[kind]} for {p.label}: {RETURN_RISKS[kind]}"
        for p in periods for kind in (GSTR1, GSTR3B) if (p.code, kind) not in filed
    ]
    return problems, periods


# ---------- the check ----------

def check_gstin(
    gstin: str, invoice_date: date, today: date, timeout: float = sandbox_api.TIMEOUT_SECONDS
) -> GstCheck:
    """Whether the vendor's GSTIN was active on the invoice date and its returns are filed."""
    if not is_configured():
        return GstCheck(STATUS_UNAVAILABLE, "Check unavailable: the Sandbox GST check is not set up.")
    try:
        registry = _registry_check(gstin, invoice_date, timeout)
        if registry is not None and not registry.registered:
            return GstCheck(STATUS_WARNING, f"{registry.problems[0]}.")
        filing = _filing_problems(gstin, invoice_date, today, timeout)
    except sandbox_api.SandboxError as exc:
        log.warning("Vendor GST check skipped: %s", exc)
        return GstCheck(STATUS_UNAVAILABLE, "Check unavailable: Sandbox did not answer. Try again shortly.")

    problems = (registry.problems if registry else []) + (filing[0] if filing else [])
    if problems:
        unknown = ([] if registry is not None else ["registry status unavailable"]) + (
            [] if filing is not None else ["filing status unavailable"])
        return GstCheck(STATUS_WARNING, "; ".join(problems + unknown) + ".")
    if registry is None or filing is None:
        return GstCheck(STATUS_UNAVAILABLE, "Check unavailable: Sandbox's answer was incomplete. Try again shortly.")
    checked = ", ".join(p.label for p in filing[1])
    return GstCheck(STATUS_OK, f"GSTIN active on the invoice date; GSTR-1 and GSTR-3B filed for {checked}.")


def check_invoice(
    db: Session, invoice: VendorInvoice, today: date | None = None, quick: bool = False
) -> GstCheck | None:
    """Check the GSTIN on the vendor invoice and save the outcome on it (the caller commits).

    ``quick`` (while a bill is being recorded) uses QUICK_TIMEOUT_SECONDS per Sandbox call.
    None, and nothing saved, when the invoice carries no GSTIN.
    """
    gstin = (invoice.vendor_gstin or "").strip().upper()
    if not gstin:
        return None
    timeout = QUICK_TIMEOUT_SECONDS if quick else sandbox_api.TIMEOUT_SECONDS
    result = check_gstin(gstin, invoice.invoice_date, today or business_date(), timeout)
    invoice.gst_check_status = result.status
    invoice.gst_check_message = result.message
    invoice.gst_checked_at = utcnow()
    db.flush()
    return result
