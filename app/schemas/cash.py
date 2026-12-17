from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.fields import Name, Percent, Phone, PositiveMoney
from app.schemas.invoice_agent import Reasoned


class CashEntryCreate(BaseModel):
    direction: Literal["IN", "OUT"]
    entry_date: date
    amount: PositiveMoney  # rupees and paise: at most 2 decimal places
    # UPS codes (project vendor service ids); the amount is divided equally over them.
    assignment_ids: list[int] = Field(min_length=1, max_length=100)
    # Cash receipt: the cash agent who carried the cash. Cash paid out: the agent (from the Agents
    # page) it was paid to; older clients may still name a cash agent instead.
    cash_agent_id: int | None = None
    agent_id: int | None = None
    # Cash receipt only: the vendor the cash came from. Every UPS code must be that vendor's.
    vendor_id: int | None = None
    note: str | None = Field(None, max_length=2000)
    # The voided entry this one replaces.
    replaces_entry_id: int | None = None

    @field_validator("assignment_ids")
    @classmethod
    def _unique(cls, v: list[int]) -> list[int]:
        if len(set(v)) != len(v):
            raise ValueError("Each UPS code can be chosen once")
        return v

    @model_validator(mode="after")
    def _one_agent(self) -> "CashEntryCreate":
        if self.direction == "IN" and (self.cash_agent_id is None or self.agent_id is not None):
            raise ValueError("A cash receipt names the cash agent who carried it.")
        if self.direction == "OUT" and (self.cash_agent_id is None) == (self.agent_id is None):
            raise ValueError("Cash paid out names the agent it was paid to.")
        return self


class CashLineOut(BaseModel):
    assignment_id: int
    code: str
    amount: float


class CashEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    direction: str
    entry_date: date
    amount: float
    cash_agent_id: int | None
    # The agent (from the Agents page) cash was paid out to, when it was.
    agent_id: int | None = None
    # The cash agent's name, or the referral agent's on an entry made before cash agents.
    agent_name: str | None
    commission_rate: float
    commission_amount: float
    vendor_id: int | None
    vendor_name: str | None
    note: str | None
    lines: list[CashLineOut]
    created_at: datetime
    gross_amount: float | None = None
    voided_at: datetime | None = None
    voided_by_name: str | None = None
    void_reason: str | None = None
    replaces_entry_id: int | None = None
    replaced_by_entry_id: int | None = None


class UpsCodeOut(BaseModel):
    id: int
    code: str
    project_id: int
    project_code: str
    project_title: str
    service_title: str
    vendor_id: int
    vendor_name: str
    # The UPS code's amount (agreed cost before GST): the most cash it can carry each way.
    agreed_cost: float
    cash_received: float
    cash_paid: float
    needs_reconciliation: bool = False
    # What the vendor was paid on this code (released payouts); only for vendors in the cash settlement flow.
    paid_to_vendor: float | None = None
    # Flow vendors only: gross already handed back on this code (the receipt cap is paid_to_vendor minus this),
    # and the vendor's cash return fee percent.
    gross_received: float | None = None
    cash_return_fee_rate: float | None = None
    # The vendor's bills on this code with GST and after TDS, the vendor's commission on them, and
    # the two subtracted: what comes back. A receipt's gross (cash + agent commission) may go up to
    # that, or to the code's amount if that is higher.
    vendor_payable: float = 0.0
    vendor_commission: float = 0.0
    payable_less_commission: float = 0.0
    # Cash received so far plus the agents' commission on it: what counts against that limit.
    received_with_commission: float = 0.0


class PayeeAgentOut(BaseModel):
    """An agent from the Agents page that cash can be paid out to."""

    id: int
    name: str
    commission_rate: float


class CashAgentCreate(BaseModel):
    name: Name
    phone: Phone
    commission_rate: Percent


class CashAgentUpdate(BaseModel):
    """An edit sends only what changes. The Group Co agent keeps a 0% commission and stays active."""

    name: Name | None = None
    phone: Phone | None = None
    commission_rate: Percent | None = None
    is_active: bool | None = None


class CashAgentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    phone: str | None
    commission_rate: float
    is_group_company: bool
    is_active: bool


class CashMonthOut(BaseModel):
    month: str  # YYYY-MM
    invoice_taxable: float
    invoice_gst: float
    invoice_total: float
    invoice_count: int
    cash_received: float
    cash_paid: float  # cash payouts plus non-voided agent handovers
    handed_to_agents: float = 0  # the handover part of cash_paid; never add it to cash_paid again


class ReceiptCorrection(Reasoned):
    gross_amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    commission_amount: Decimal = Field(ge=0, max_digits=18, decimal_places=2)
