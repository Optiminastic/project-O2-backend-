from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator

from app.models.enums import ReportReviewStatus, ApprovalStatus, VerificationStatus, PaymentMode
from app.schemas.fields import (
    OptionalBankReference,
    Money,
    Name,
    OptionalName,
    OptionalText,
    PastDate,
    PositiveMoney,
)


# ---------- Reports ----------
class ReportCreate(BaseModel):
    vendor_id: int | None = None
    client_id: int | None = None
    allocation_id: int | None = None
    project_name: Name
    reporting_period: OptionalName = None
    report_type: OptionalName = None
    uploaded_file: OptionalText = None
    submission_date: PastDate | None = None
    internal_reviewer: OptionalName = None
    remarks: OptionalText = None


class ReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    vendor_id: int | None
    client_id: int | None
    allocation_id: int | None
    project_name: str
    reporting_period: str | None
    report_type: str | None
    uploaded_file: str | None
    submission_date: date | None
    internal_reviewer: str | None
    remarks: str | None
    review_status: ReportReviewStatus
    created_at: datetime


class EmailReportRequest(BaseModel):
    to_email: EmailStr | None = None  # defaults to client email
    subject: OptionalName = None
    body: OptionalText = None


class EmailLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    report_id: int
    to_email: str
    subject: str
    delivery_status: str
    sent_by: str | None
    created_at: datetime


# ---------- Approvals ----------
class ApprovalCreate(BaseModel):
    payee_name: Name
    amount: PositiveMoney
    purpose: OptionalText = None
    vendor_invoice_id: int | None = None
    tax_deductions: Money = 0.0
    # Left at 0, worked out as the amount less tax deductions.
    net_payable: Money = 0.0
    bank_details: OptionalText = None

    @model_validator(mode="after")
    def _within_amount(self):
        if self.tax_deductions > self.amount:
            raise ValueError("Tax deductions cannot be more than the amount.")
        if self.net_payable > self.amount:
            raise ValueError("Net payable cannot be more than the amount.")
        return self


class ApprovalDecision(BaseModel):
    approve: bool
    comment: OptionalText = None

    @model_validator(mode="after")
    def _reason_for_rejection(self):
        if not self.approve and not self.comment:
            raise ValueError("Give a reason when rejecting a payment.")
        return self


class PaymentRelease(BaseModel):
    # The bank reference (UTR) is optional: blank or missing is stored as none.
    payment_reference: OptionalBankReference = None


class ApprovalActionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    approver_name: str
    approver_role: str
    decision: str
    comments: str | None
    created_at: datetime


class ApprovalStageOut(BaseModel):
    """One sign-off stage of a payout. ``state`` is done, waiting, rejected or pending."""

    model_config = ConfigDict(from_attributes=True)

    key: str
    label: str
    role: str
    state: str
    approver_id: int | None = None
    approver_name: str | None = None
    approved_at: datetime | None = None


class ApprovalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    payee_name: str
    amount: float
    purpose: str | None
    vendor_invoice_id: int | None
    vendor_id: int | None = None
    tax_deductions: float
    net_payable: float
    bank_details: str | None
    status: ApprovalStatus
    # Who raised the payout, and which approval table its round follows (1 old chain, 2 current):
    # together they say which stages the raiser may not sign (maker-checker).
    requested_by_id: int | None = None
    approval_scheme: int = 2
    cfo_comment: str | None
    ceo_comment: str | None
    payment_reference: str | None
    released_at: datetime | None
    created_at: datetime
    # How a vendor payout is split over its bills and their service lines.
    allocations: list["PayoutAllocationOut"] = []
    # The sign-off stages in order. Empty for payouts approved under the old single CEO sign-off.
    stages: list[ApprovalStageOut] = []


class PayoutAllocationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    vendor_invoice_id: int
    invoice_number: str
    line_id: int | None
    code: str | None  # the UPS code, None for a bill from before service lines
    amount: float


class VendorPayoutCreate(BaseModel):
    """Pay a vendor for some of its bills.

    ``split`` decides how the amount is shared: ``services`` divides it equally across
    every service line (UPS code) on the bills; ``oldest`` pays the oldest bill first.
    """

    vendor_id: int
    vendor_invoice_ids: list[int] = Field(min_length=1)
    amount: PositiveMoney
    split: Literal["services", "oldest"] = "services"
    purpose: OptionalText = None
    bank_details: OptionalText = None


class PayableLineOut(BaseModel):
    line_id: int | None
    code: str | None
    service_title: str | None
    payable: float
    committed: float
    paid: float
    due: float


class VendorPayableOut(BaseModel):
    """A vendor bill and what is still owed on it, overall and per service line."""

    invoice_id: int
    invoice_number: str
    invoice_date: date
    project_id: int | None
    status: str
    amount_payable: float  # net payable less commission
    committed: float  # on payouts raised and not rejected
    paid: float  # on payouts released
    due: float  # amount_payable - committed
    lines: list[PayableLineOut]


class ApprovalDetail(ApprovalOut):
    actions: list[ApprovalActionOut] = []


# ---------- Payment receipts (client money in) ----------
class PaymentReceiptOut(BaseModel):
    """A recorded client payment, enriched with its invoice number / client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    invoice_id: int
    invoice_number: str
    # The proforma the tax invoice was issued from (None for invoices raised before proformas).
    proforma_number: str | None = None
    client_id: int
    amount: float
    payment_date: date
    payment_mode: PaymentMode
    bank_name: str | None
    bank_reference: str | None
    tds_deducted: float
    gst_component: float
    remarks: str | None


# ---------- Verification ----------
class BankTransactionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    statement_id: int
    txn_date: date | None
    amount: float
    utr_reference: str | None
    narration: str | None
    counterparty: str | None
    verification_status: VerificationStatus
    matched_payment_id: int | None
    matched_approval_id: int | None
    match_note: str | None


class BankStatementOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    file_name: str
    bank_name: str | None
    account_number: str | None
    uploaded_by: str | None
    transaction_count: int
    matched_count: int
    created_at: datetime


class BankStatementDetail(BankStatementOut):
    transactions: list[BankTransactionOut] = []


# ---------- Audit ----------
class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    actor_name: str | None
    actor_role: str | None
    action: str
    entity_type: str
    entity_id: int | None
    detail: str | None
    created_at: datetime


# ---------- GST lookup ----------
class GstLookupOut(BaseModel):
    """Result of verifying/looking up a GSTIN.

    `valid` reflects the format + checksum check (always computed offline).
    `pan` and `state` are derived from the number itself. `legal_name`,
    `trade_name` and `address` are only populated when a live provider key is
    configured and the lookup succeeds. `source` is "gstverify" or "offline".
    """

    gstin: str
    valid: bool
    pan: str | None = None
    state: str | None = None
    state_code: str | None = None
    legal_name: str | None = None
    trade_name: str | None = None
    address: str | None = None
    status: str | None = None  # registration status, e.g. "Active"
    taxpayer_type: str | None = None  # "Regular" / "Composition"
    constitution: str | None = None  # e.g. "Private Limited Company"
    registration_date: str | None = None  # as the provider returns it (GSTVerify: DD/MM/YYYY)
    cancellation_date: str | None = None
    nature_of_business: list[str] | None = None
    einvoice_enabled: bool | None = None  # whether e-invoicing (IRN) applies
    source: str = "offline"
    message: str | None = None
    # Prepaid GSTVerify balance after this lookup (None when unknown / offline).
    credits_remaining: int | None = None


# ---------- Dashboard ----------
class CashflowPoint(BaseModel):
    """One bucket of real received revenue (a week / month / year)."""

    label: str
    value: float


class DashboardSummary(BaseModel):
    total_clients: int
    total_vendors: int
    total_invoices: int
    net_receivable: float
    net_payable: float
    pending_approvals: int
    gst_payable: float  # output GST less input credit, never negative
    reconciliation_rate: float
    recent_invoices: list[dict]
    approvals_queue: list[dict]
    cashflow: list[dict]


class ProjectProfitOut(BaseModel):
    project_id: int
    code: str
    title: str
    client_name: str | None
    billed: float  # client invoices before GST, cancelled excluded
    vendor_cost: float  # vendor invoices before GST
    profit: float
    profit_rate: float | None  # % of billed; None when nothing is billed yet
    level: str | None  # "below_minimum" (under 1%) or "below_alert" (under 9.4%)


class ProfitOut(BaseModel):
    """Client invoices less vendor invoices for the period, and every project under the CEO alert rate."""

    alert_rate: float
    minimum_rate: float
    invoice_taxable: float
    invoice_gst: float
    invoice_total: float
    vendor_cost: float
    profit: float
    profit_rate: float | None
    low_profit_projects: list[ProjectProfitOut]
