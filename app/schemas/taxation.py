from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, Field, model_validator

from app.schemas.fields import PastDate, PositiveMoney, TaxDocumentNumber, blank_to_none

Reference = Annotated[TaxDocumentNumber | None, BeforeValidator(blank_to_none)]


class GstTotals(BaseModel):
    taxable: float
    cgst: float
    sgst: float
    igst: float
    total: float


class TaxSummary(BaseModel):
    """The month's tax position: GST to pay after input credit, and TDS on both sides."""

    output_gst: GstTotals  # on our issued tax invoices
    input_gst: GstTotals  # on vendor bills we can claim as input credit
    input_gst_ineligible: float  # GST on bills from vendors without a GSTIN
    net_gst_payable: float
    gst_credit_carried: float  # input credit left over when it exceeds output GST
    sales_count: int
    purchase_count: int
    client_tds_deducted: float
    client_tds_certificates_pending: int
    vendor_tds_deducted: float
    vendor_tds_deposited: float
    vendor_tds_to_deposit: float
    vendor_tds_overdue_count: int


class SalesGstRow(BaseModel):
    invoice_id: int
    invoice_number: str
    invoice_date: date
    client_name: str
    client_gstin: str | None
    taxable_value: float
    gst_rate: float
    cgst: float
    sgst: float
    igst: float
    gst_amount: float
    total_amount: float
    # What the client has settled (cash plus TDS) and what is still due, each
    # split into principal (taxable value) and GST in the invoice's own ratio.
    paid_principal: float
    paid_gst: float
    pending_principal: float
    pending_gst: float


class PurchaseGstRow(BaseModel):
    vendor_invoice_id: int
    vendor_id: int
    invoice_number: str
    invoice_date: date
    vendor_name: str
    vendor_gstin: str | None
    taxable_value: float
    gst_rate: float | None  # None on bills recorded before the split existed
    cgst: float | None
    sgst: float | None
    igst: float | None
    gst_amount: float
    itc_eligible: bool


class ClientTdsRow(BaseModel):
    payment_id: int
    payment_date: date
    invoice_id: int
    invoice_number: str
    client_name: str
    tds_deducted: float
    certificate_number: str | None
    certificate_date: date | None


class VendorTdsRow(BaseModel):
    vendor_invoice_id: int
    vendor_id: int
    invoice_number: str
    invoice_date: date
    vendor_name: str
    vendor_pan: str | None
    section_label: str
    tds_rate: float
    tds_amount: float
    due_date: date
    deposited_on: date | None
    challan_number: str | None
    overdue: bool


def _both_or_neither(number: str | None, day: date | None, what: str) -> None:
    if (number is None) != (day is None):
        raise ValueError(f"Give both the {what} number and its date, or neither to clear it.")


class CertificateIn(BaseModel):
    certificate_number: Reference = None
    certificate_date: PastDate | None = None

    @model_validator(mode="after")
    def _complete(self):
        _both_or_neither(self.certificate_number, self.certificate_date, "certificate")
        return self


class DepositIn(BaseModel):
    challan_number: Reference = None
    deposited_on: PastDate | None = None

    @model_validator(mode="after")
    def _complete(self):
        _both_or_neither(self.challan_number, self.deposited_on, "challan")
        return self


# "2026-27": a financial year from April 2026 to March 2027.
FINANCIAL_YEAR_PATTERN = r"^[0-9]{4}-[0-9]{2}$"


class QuarterIn(BaseModel):
    """A quarter of a financial year ("2026-27", quarter 1 is April to June)."""

    financial_year: Annotated[str, Field(pattern=FINANCIAL_YEAR_PATTERN)]
    quarter: Annotated[int, Field(ge=1, le=4)]

    @model_validator(mode="after")
    def _consecutive_years(self):
        start, end = int(self.financial_year[:4]), int(self.financial_year[5:])
        if (start + 1) % 100 != end:
            raise ValueError(f"Financial year {self.financial_year} is not two years in a row, like 2026-27.")
        return self


class ClientTdsCertificateIn(QuarterIn):
    """A client's Form 16A for one quarter. Sent as form fields with the certificate file."""

    client_id: int
    certificate_number: TaxDocumentNumber
    certificate_date: PastDate
    tds_amount: PositiveMoney


class ClientTdsCertificateOut(BaseModel):
    id: int
    client_id: int
    client_name: str
    financial_year: str
    quarter: int
    certificate_number: str
    certificate_date: date
    tds_amount: float
    file_name: str
    # The TDS on the client's receipts paid in the quarter, and how many receipts.
    recorded_tds: float
    receipts: int
    # Certificate less receipts: below zero is TDS the client has not deposited.
    difference: float
    status: str


class VendorTdsCertificateIn(QuarterIn):
    """The Form 16A we issue a vendor for one quarter. Sent as form fields with the certificate file."""

    vendor_id: int
    certificate_number: TaxDocumentNumber
    certificate_date: PastDate
    tds_amount: PositiveMoney


class VendorTdsCertificateOut(BaseModel):
    id: int
    vendor_id: int
    vendor_name: str
    vendor_email: str
    financial_year: str
    quarter: int
    certificate_number: str
    certificate_date: date
    tds_amount: float
    file_name: str
    emailed_at: datetime | None
    # The TDS on the vendor's bills dated in the quarter, and how many bills.
    recorded_tds: float
    bills: int
    # Certificate less bills: below zero is TDS we deducted that the certificate does not show.
    difference: float
    status: str


class VendorForm16aSent(BaseModel):
    to_email: str
    emailed: bool
    # Not emailed because sending failed, though email is set up (false when email is not set up).
    failed: bool = False


# ---------- Optiminastic's Form 26AS ----------

class Form26asStatementOut(BaseModel):
    id: int
    financial_year: str
    quarter: int
    pan: str | None
    file_name: str
    deductors: int
    created_at: datetime


class Form26asClientRow(BaseModel):
    """A client's TDS: on our receipts vs deposited under its TAN in the 26AS.

    Year to date runs from 1 April to the end of the statement's quarter. The quarter's 26AS
    figure is empty when the previous quarter's statement is not uploaded.
    """

    client_id: int
    client_name: str
    tan: str
    receipts_tds: float
    deposited_tds: float | None
    # Deposited less receipts: below zero is TDS the client kept back but has not deposited.
    difference: float
    # matched, short, excess, or not_in_26as (the TAN does not appear in the statement).
    status: str
    quarter_receipts_tds: float
    quarter_deposited_tds: float | None


class Form26asUnmatchedRow(BaseModel):
    """A deductor in the 26AS whose TAN is no client's."""

    tan: str
    name: str
    amount_paid: float
    tds_deducted: float
    tds_deposited: float


class Form26asClientWithoutTan(BaseModel):
    client_id: int
    client_name: str
    receipts_tds: float


class Form26asReconciliationOut(BaseModel):
    statement: Form26asStatementOut
    clients: list[Form26asClientRow]
    unmatched: list[Form26asUnmatchedRow]
    clients_without_tan: list[Form26asClientWithoutTan]
