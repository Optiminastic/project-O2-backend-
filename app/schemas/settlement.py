from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, field_validator

from app.services.settlement import STEP_KEYS

MAX_NOTE_LENGTH = 2000


class ReconcileIn(BaseModel):
    """Notes keyed "{key}:{party}" (party empty for project-wide steps), one per difference (short, over, or not yet with an expected value)."""

    notes: dict[str, Annotated[str, Field(max_length=MAX_NOTE_LENGTH)]] | None = Field(default=None, max_length=200)

    @field_validator("notes")
    @classmethod
    def _known_steps(cls, notes: dict[str, str] | None) -> dict[str, str] | None:
        unknown = sorted(k for k in notes or {} if ":" not in k or k.partition(":")[0] not in STEP_KEYS)
        if unknown:
            raise ValueError("Notes must be keyed by a settlement step: " + ", ".join(unknown))
        return notes


class SnapshotSummary(BaseModel):
    version: int
    finalized_by_name: str | None
    finalized_at: datetime
    content_hash: str


class EventOut(BaseModel):
    from_status: str
    to_status: str
    reason: str | None
    user_name: str | None
    created_at: datetime
    snapshot_version: int | None


class SettlementView(BaseModel):
    project_id: int
    status: str
    cleared: bool
    current_version: int | None
    settlement: dict
    changed_since_finalized: list[str]


class VersionsOut(BaseModel):
    snapshots: list[SnapshotSummary]
    events: list[EventOut]


class SnapshotOut(SnapshotSummary):
    hash_valid: bool
    settlement: dict
