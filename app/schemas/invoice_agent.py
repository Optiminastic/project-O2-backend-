from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

from app.services.invoice_agents import MAX_BATCH


class Reasoned(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("A reason is required")
        return v


class RateConfirm(Reasoned):
    rate: Decimal = Field(ge=0, le=100, max_digits=8, decimal_places=4)


class AgentChange(Reasoned):
    agent_id: int


class AgentEventOut(BaseModel):
    id: int
    kind: str
    old_agent_id: int | None
    old_agent_name: str | None
    new_agent_id: int | None
    new_agent_name: str | None
    old_rate: float | None
    new_rate: float | None
    old_amount: float | None
    new_amount: float | None
    reason: str | None
    user_name: str | None
    created_at: datetime


class BatchPreviewIn(BaseModel):
    invoice_ids: list[int] = Field(min_length=1, max_length=MAX_BATCH)
    rate: Decimal = Field(ge=0, le=100, max_digits=8, decimal_places=4)

    @field_validator("invoice_ids")
    @classmethod
    def _unique(cls, v: list[int]) -> list[int]:
        if len(set(v)) != len(v):
            raise ValueError("Each invoice can be chosen once")
        return v


class BatchConfirmIn(BatchPreviewIn, Reasoned):
    pass


class BatchRowOut(BaseModel):
    invoice_id: int
    number: str | None
    agent_id: int | None
    agent_name: str | None
    taxable: float
    commission: float
    ok: bool
    problem: str | None


class BatchResultOut(BaseModel):
    batch_id: str
    invoice_ids: list[int]
