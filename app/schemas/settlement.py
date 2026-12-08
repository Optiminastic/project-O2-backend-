from datetime import datetime

from pydantic import BaseModel, Field


class ReconcileIn(BaseModel):
    """Notes keyed "{key}:{party}" (party empty for project-wide steps), one per short or over step."""

    notes: dict[str, str] | None = Field(default=None, max_length=200)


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
