from datetime import datetime

from pydantic import BaseModel


class GateOut(BaseModel):
    enabled: bool
    since: datetime | None
    by_name: str | None


class ClearanceEventOut(BaseModel):
    id: int
    action: str
    document_name: str | None
    document_sha256: str | None
    note: str | None
    reason: str | None
    user_name: str | None
    created_at: datetime
