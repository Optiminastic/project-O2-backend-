from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator


class HandoverCreate(BaseModel):
    agent_id: int
    amount: Decimal = Field(gt=0, le=1_000_000_000, max_digits=18, decimal_places=2)  # rupees and paise
    handover_date: date
    received_by: str = Field(min_length=1, max_length=160)

    @field_validator("received_by")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Say who received the cash")
        return v


class HandoverOut(BaseModel):
    id: int
    agent_id: int
    agent_name: str
    amount: float
    handover_date: date
    received_by: str
    created_by_id: int | None
    created_by_name: str | None
    slip_name: str | None
    slip_uploaded_at: datetime | None
    slip_uploaded_by_id: int | None
    slip_uploaded_by_name: str | None
    slip_verified_at: datetime | None
    slip_verified_by_name: str | None
    voided_at: datetime | None
    voided_by_name: str | None
    void_reason: str | None
    state: str
