from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator

from app.models.enums import VendorApprovalStatus, AllocationStatus, InvoiceStatus
from app.schemas.fields import (
    AccountNumber,
    Gstin,
    LongText,
    GstRate,
    Ifsc,
    InvoiceNumber,
    Money,
    Name,
    OptionalCin,
    OptionalGstin,
    OptionalName,
    OptionalPan,
    OptionalPhone,
    OptionalText,
    OptionalUdyam,
    PastDate,
    Percent,
    PositiveMoney,
    check_date_order,
    check_pan_matches_gstin,
)
from app.services.identifiers import pan_of_gstin
from app.services.taxation import DEFAULT_VENDOR_TDS_SECTION, TDS_SECTIONS


SharePercent = Field(default=None, ge=0, le=100, max_digits=8, decimal_places=4)

TdsSectionKey = Literal[tuple(TDS_SECTIONS)]  # type: ignore[valid-type]


class VendorBankAccountIn(BaseModel):
    account_holder: Name
    bank_name: Name
    account_number: AccountNumber
    ifsc_code: Ifsc


class VendorServiceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    sac_code: str | None
    is_active: bool


class VendorBankAccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    account_holder: str
    bank_name: str
    account_number: str
    ifsc_code: str


def _no_repeated_accounts(accounts: list[VendorBankAccountIn]) -> None:
    numbers = [(a.ifsc_code, a.account_number) for a in accounts]
    if len(numbers) != len(set(numbers)):
        raise ValueError("The same bank account is listed twice.")


class VendorCreate(BaseModel):
    """The vendor form as the PROJECT O2 sheet lays it out.

    Name, email, GSTIN, address, the TDS rate, the MSME answer and at least one bank
    account are required; the Udyam number and COI are optional. The PAN is taken
    from the GSTIN when not sent.
    """

    business_name: Name
    email: EmailStr
    gst_number: Gstin
    address: LongText
    phone: OptionalPhone = None
    pan: OptionalPan = None
    msme: bool
    msme_number: OptionalUdyam = None
    coi: OptionalCin = None
    bank_accounts: list[VendorBankAccountIn] = Field(min_length=1)
    is_group_company: bool = False
    default_tds_section: TdsSectionKey = DEFAULT_VENDOR_TDS_SECTION
    # Optiminastic's commission (%), kept back from what the vendor is paid; prefilled on each bill.
    commission_rate: Percent = 0.0
    # Catalogue services the vendor provides; editable later from the vendor's page.
    service_ids: list[int] = []

    @model_validator(mode="after")
    def _consistent(self):
        if not self.msme:
            self.msme_number = None
        check_pan_matches_gstin(self.pan, self.gst_number)
        self.pan = self.pan or pan_of_gstin(self.gst_number)
        _no_repeated_accounts(self.bank_accounts)
        return self


class VendorUpdate(BaseModel):
    """An edit sends only what changes, but cannot blank a required field."""

    business_name: Name | None = None
    email: EmailStr | None = None
    gst_number: Gstin | None = None
    address: LongText | None = None
    phone: OptionalPhone = None
    pan: OptionalPan = None
    msme: bool | None = None
    msme_number: OptionalUdyam = None
    coi: OptionalCin = None
    # When sent, replaces the vendor's bank accounts. Leave out to keep them.
    bank_accounts: list[VendorBankAccountIn] | None = Field(default=None, min_length=1)
    approval_status: VendorApprovalStatus | None = None
    is_group_company: bool | None = None
    default_tds_section: TdsSectionKey | None = None
    commission_rate: Percent | None = None
    bill_share_rate: Decimal | None = SharePercent
    cash_return_fee_rate: Decimal | None = SharePercent

    @model_validator(mode="after")
    def _consistent(self):
        if self.msme is False:
            self.msme_number = None
        check_pan_matches_gstin(self.pan, self.gst_number)
        if self.gst_number and not self.pan:
            self.pan = pan_of_gstin(self.gst_number)
        _no_repeated_accounts(self.bank_accounts or [])
        return self


class VendorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    business_name: str
    legal_name: str | None
    contact_person: str | None
    email: str
    phone: str | None
    address: str | None
    gst_number: str | None
    msme: bool
    msme_number: str | None
    coi: str | None
    pan: str | None
    pan_status: str | None = None
    pan_checked_at: datetime | None = None
    bank_accounts: list[VendorBankAccountOut]
    tax_applicable: bool
    compliance_documents: str | None
    annual_service_contract: str | None
    approval_status: VendorApprovalStatus
    is_verified: bool
    is_group_company: bool
    default_tds_section: str | None
    commission_rate: float = 0.0
    bill_share_rate: float | None = None
    cash_return_fee_rate: float | None = None
    in_cash_settlement: bool = False
    services: list[VendorServiceOut] = []
    created_at: datetime


class VendorServicesIn(BaseModel):
    """The catalogue services a vendor provides. Replaces the vendor's list."""

    service_ids: list[int]


class AllocationCreate(BaseModel):
    vendor_id: int
    client_id: int | None = None
    project_name: Name
    scope_of_work: OptionalText = None
    agreed_cost: Money = 0.0
    vendor_margin: Money = 0.0
    allocation_percent: Percent = 100.0
    start_date: date | None = None
    end_date: date | None = None
    expected_report_date: date | None = None
    internal_owner: OptionalName = None
    status: AllocationStatus = AllocationStatus.NOT_STARTED

    @model_validator(mode="after")
    def _dates_in_order(self):
        check_date_order(self.start_date, self.end_date, "the start date", "The end date")
        return self


class AllocationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    vendor_id: int
    client_id: int | None
    project_name: str
    scope_of_work: str | None
    agreed_cost: float
    vendor_margin: float
    allocation_percent: float
    start_date: date | None
    end_date: date | None
    expected_report_date: date | None
    internal_owner: str | None
    status: AllocationStatus




class VendorInvoiceLineIn(BaseModel):
    """What the bill charges against one of the vendor's project service codes, before GST."""

    assignment_id: int
    amount: PositiveMoney


class VendorInvoiceCreate(BaseModel):
    """A vendor's bill. GST and TDS are worked out from the rate, the state and the TDS section.

    Every bill charges one or more of the vendor's project service codes, all on
    one project; the bill's amount is the sum of its lines.
    """

    vendor_id: int
    invoice_number: InvoiceNumber
    invoice_date: PastDate
    lines: list[VendorInvoiceLineIn] = Field(min_length=1)
    gst_rate: GstRate = 18.0
    # Overridden by the supplier's GSTIN when its state is known: IGST when it is not ours.
    is_interstate: bool = False
    # Left out, the vendor's usual TDS section.
    tds_section: TdsSectionKey | None = None
    # Optiminastic's commission (%) on this bill; left out, the vendor's usual rate.
    commission_rate: Percent | None = None
    # The supplier as printed on the bill. Left out, the vendor's own details are used.
    supplier_gstin: OptionalGstin = None
    supplier_name: OptionalName = None
    supplier_address: OptionalText = None
    supplier_coi: OptionalCin = None


class BillReadingLine(BaseModel):
    """One line read from a vendor's bill. ``assignment_id`` is empty when it matched none of the vendor's codes."""

    assignment_id: int | None = None
    code: str | None = None
    service_title: str | None = None
    description: str = ""
    amount: float  # before GST


class BillReading(BaseModel):
    """What was read from a vendor's bill, to fill the bill form. Empty fields could not be read."""

    invoice_number: str | None = None
    invoice_date: date | None = None
    supplier_gstin: str | None = None
    supplier_name: str | None = None
    supplier_address: str | None = None
    gst_rate: float | None = None
    # Set when every matched line is on the same project.
    project_id: int | None = None
    lines: list[BillReadingLine] = []
    # What the user should check, in plain words.
    notes: list[str] = []


class VendorInvoiceLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    assignment_id: int
    code: str
    service_title: str
    amount: float


class VendorInvoiceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    vendor_id: int
    project_id: int | None
    invoice_number: str
    invoice_date: date
    invoice_amount: float
    gst_amount: float
    gst_rate: float | None
    is_interstate: bool
    cgst: float | None
    sgst: float | None
    igst: float | None
    vendor_gstin: str | None
    # The vendor GST check: ok, warning or unavailable; empty when the bill has no GSTIN.
    gst_check_status: str | None = None
    gst_check_message: str | None = None
    gst_checked_at: datetime | None = None
    tds_applicable: bool
    tds_section: str | None
    tds_rate: float
    tds_amount: float
    tds_deposited_on: date | None
    tds_challan_number: str | None
    net_payable: float
    commission_rate: float = 0.0
    commission_amount: float = 0.0
    # What the vendor is owed: the net payable (the commission is recorded, not kept back).
    amount_payable: float = 0.0
    # Paid so far by released outward payments; 0 until the first one goes out.
    amount_paid: float = 0.0
    document_name: str | None = None
    supplier_name: str | None = None
    supplier_address: str | None = None
    supplier_coi: str | None = None
    report_submitted: bool
    status: InvoiceStatus
    # When the latest released payout on this bill went out; empty until the vendor is paid.
    last_paid_at: datetime | None = None
    # Empty only on bills recorded before vendors were assigned per service.
    lines: list[VendorInvoiceLineOut] = []
    created_at: datetime
