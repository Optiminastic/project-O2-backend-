"""Cash settlement records: handovers to referral agents, settlement state, and insert-only history."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import DDL, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, event, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.mixins import TimestampMixin
from app.schema_upgrades import INSERT_ONLY_FUNCTION, INSERT_ONLY_TABLES, insert_only_trigger

SETTLEMENT_DRAFT = "Draft"
SETTLEMENT_RECONCILED = "Reconciled"
SETTLEMENT_FINALIZED = "Finalized"

AGENT_EVENT_CAPTURED = "captured_at_issue"
AGENT_EVENT_HISTORICAL = "historical_rate_confirmed"
AGENT_EVENT_CEO_CHANGE = "ceo_agent_change"
AGENT_EVENT_HOUSE_ZERO = "house_agent_zero"


class AgentCashHandover(Base, TimestampMixin):
    """Cash handed to a referral agent on a project. Never deleted: voided with a reason."""

    __tablename__ = "agent_cash_handovers"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    handover_date: Mapped[date] = mapped_column(Date)
    received_by: Mapped[str] = mapped_column(String(160))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    slip_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    slip_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    slip_uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    slip_uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    slip_verified_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    slip_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    voided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    void_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    agent: Mapped["Agent"] = relationship()  # noqa: F821

    @property
    def is_voided(self) -> bool:
        return self.voided_at is not None


class SettlementSnapshot(Base):
    """One finalization of a project's settlement. Insert-only."""

    __tablename__ = "settlement_snapshots"
    __table_args__ = (UniqueConstraint("project_id", "version", name="uq_settlement_snapshots_project_version"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    version: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict] = mapped_column(JSONB)
    content_hash: Mapped[str] = mapped_column(String(64))
    finalized_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    finalized_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProjectSettlement(Base):
    """The current state of a project's settlement. No row means Draft."""

    __tablename__ = "project_settlements"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), unique=True)
    status: Mapped[str] = mapped_column(String(20), default=SETTLEMENT_DRAFT)
    current_snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("settlement_snapshots.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SettlementEvent(Base):
    """A settlement state change. Insert-only."""

    __tablename__ = "settlement_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    from_status: Mapped[str] = mapped_column(String(20))
    to_status: Mapped[str] = mapped_column(String(20))
    snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("settlement_snapshots.id"), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CashReceiptCorrection(Base):
    """Finance's correction of an older receipt's gross and fee. Insert-only."""

    __tablename__ = "cash_receipt_corrections"

    id: Mapped[int] = mapped_column(primary_key=True)
    cash_entry_id: Mapped[int] = mapped_column(ForeignKey("cash_entries.id"), index=True)
    old_gross_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    new_gross_amount: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    old_commission_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    new_commission_amount: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    reason: Mapped[str] = mapped_column(Text)
    corrected_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    corrected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InvoiceAgentEvent(Base):
    """A capture, confirmation or CEO change of an invoice's agent and commission. Insert-only."""

    __tablename__ = "invoice_agent_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("client_invoices.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    old_agent_id: Mapped[int | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    new_agent_id: Mapped[int | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    old_rate: Mapped[Decimal | None] = mapped_column(Numeric(8, 4), nullable=True)
    new_rate: Mapped[Decimal | None] = mapped_column(Numeric(8, 4), nullable=True)
    old_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    new_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CaClearanceEvent(Base):
    """A CEO turning the CA clearance gate on (with the CA's letter) or off (with a reason). Insert-only."""

    __tablename__ = "ca_clearance_events"
    __table_args__ = (
        CheckConstraint("action IN ('enabled', 'disabled')", name="ck_ca_clearance_events_action"),
        CheckConstraint("action <> 'enabled' OR document_path IS NOT NULL", name="ck_ca_clearance_enable_has_letter"),
        CheckConstraint("action <> 'disabled' OR reason IS NOT NULL", name="ck_ca_clearance_disable_has_reason"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    gate_key: Mapped[str] = mapped_column(String(40))
    action: Mapped[str] = mapped_column(String(10))
    document_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    document_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    document_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ComplianceGate(Base):
    """A switch that must be on before something may go live. Only the cash settlement gate exists."""

    __tablename__ = "compliance_gates"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(40), unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    current_event_id: Mapped[int | None] = mapped_column(ForeignKey("ca_clearance_events.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# Tests build the schema with create_all, so attach the same trigger DDL that production gets
# from schema_upgrades.SETTLEMENT. DDL treats % as a format marker, so the function's is doubled.
for _name in INSERT_ONLY_TABLES:
    _table = Base.metadata.tables[_name]
    event.listen(_table, "after_create", DDL(INSERT_ONLY_FUNCTION.replace("%", "%%")).execute_if(dialect="postgresql"))
    for _stmt in insert_only_trigger(_table.name):
        event.listen(_table, "after_create", DDL(_stmt).execute_if(dialect="postgresql"))
