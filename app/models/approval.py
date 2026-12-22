from datetime import datetime

from sqlalchemy import DDL, Integer, String, Text, Float, DateTime, ForeignKey, UniqueConstraint, Enum as SAEnum, event, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.mixins import TimestampMixin
from app.models.enums import ApprovalStatus
from app.schema_upgrades import INSERT_ONLY_FUNCTION, insert_only_trigger


class PaymentApproval(Base, TimestampMixin):
    """An outgoing-payment approval request, signed off in stages (see services/approval.py)."""

    __tablename__ = "payment_approvals"

    id: Mapped[int] = mapped_column(primary_key=True)
    payee_name: Mapped[str] = mapped_column(String(200))
    amount: Mapped[float] = mapped_column(Float)
    purpose: Mapped[str | None] = mapped_column(Text, nullable=True)
    vendor_invoice_id: Mapped[int | None] = mapped_column(
        ForeignKey("vendor_invoices.id"), nullable=True
    )
    # The vendor paid, for payouts raised against vendor bills.
    vendor_id: Mapped[int | None] = mapped_column(ForeignKey("vendors.id"), nullable=True, index=True)
    tax_deductions: Mapped[float] = mapped_column(Float, default=0.0)
    net_payable: Mapped[float] = mapped_column(Float, default=0.0)
    bank_details: Mapped[str | None] = mapped_column(Text, nullable=True)
    supporting_documents: Mapped[str | None] = mapped_column(String(300), nullable=True)

    requested_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    status: Mapped[ApprovalStatus] = mapped_column(SAEnum(ApprovalStatus), default=ApprovalStatus.DRAFT)

    cfo_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    ceo_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Bank transaction reference (UTR / txn id) of the actual payout. Optional when releasing.
    payment_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Bumped on every submission, so a resubmitted payout's stages start afresh. 0 means never
    # submitted under staged approvals (a draft, or a payout from the single CEO sign-off days).
    approval_round: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Which approval table the current round follows: 1 the old Head of Finance > CFO (> CEO)
    # chain, 2 the OM > CM > Head of Finance > CFO > Admin table. Set on every submission.
    approval_scheme: Mapped[int] = mapped_column(Integer, default=2, server_default="1")

    actions: Mapped[list["ApprovalAction"]] = relationship(
        back_populates="approval", cascade="all, delete-orphan", order_by="ApprovalAction.id"
    )
    # How a vendor payout is split over the bills (and their service lines) it settles.
    allocations: Mapped[list["PayoutAllocation"]] = relationship(
        back_populates="approval", cascade="all, delete-orphan", order_by="PayoutAllocation.id"
    )
    # Insert-only: written by services/approval.py, never through this collection.
    stage_approvals: Mapped[list["PayoutStageApproval"]] = relationship(
        viewonly=True, lazy="selectin", order_by="PayoutStageApproval.id"
    )

    @property
    def stages(self) -> list:
        """The sign-off stages this payout goes through, and how far it has got."""
        from app.services.approval import stage_chain  # noqa: PLC0415 - services import models

        return stage_chain(self)


class PayoutAllocation(Base):
    """The part of a vendor payout that settles one service line (UPS code) of one bill.

    ``line_id`` is empty only for bills recorded before per-service lines existed.
    """

    __tablename__ = "payout_allocations"

    id: Mapped[int] = mapped_column(primary_key=True)
    approval_id: Mapped[int] = mapped_column(ForeignKey("payment_approvals.id", ondelete="CASCADE"), index=True)
    vendor_invoice_id: Mapped[int] = mapped_column(ForeignKey("vendor_invoices.id"), index=True)
    line_id: Mapped[int | None] = mapped_column(ForeignKey("vendor_invoice_lines.id"), nullable=True, index=True)
    amount: Mapped[float] = mapped_column(Float, default=0.0)

    approval: Mapped["PaymentApproval"] = relationship(back_populates="allocations")
    invoice: Mapped["VendorInvoice"] = relationship()  # noqa: F821
    line: Mapped["VendorInvoiceLine | None"] = relationship()  # noqa: F821

    @property
    def invoice_number(self) -> str:
        return self.invoice.invoice_number

    @property
    def code(self) -> str | None:
        return self.line.code if self.line else None


class ApprovalAction(Base, TimestampMixin):
    """Immutable audit entry for a single approval action."""

    __tablename__ = "approval_actions"

    id: Mapped[int] = mapped_column(primary_key=True)
    approval_id: Mapped[int] = mapped_column(ForeignKey("payment_approvals.id"))
    approver_name: Mapped[str] = mapped_column(String(120))
    approver_role: Mapped[str] = mapped_column(String(40))
    decision: Mapped[str] = mapped_column(String(60))  # e.g. "CFO Approved"
    comments: Mapped[str | None] = mapped_column(Text, nullable=True)
    changes: Mapped[str | None] = mapped_column(Text, nullable=True)

    approval: Mapped["PaymentApproval"] = relationship(back_populates="actions")


class PayoutStageApproval(Base):
    """One person's sign-off of one stage of a payout, in one submission round. Insert-only.

    The unique keys hold the rules in the database too: a stage is signed once per round,
    and one person signs at most one stage of a round.
    """

    __tablename__ = "payout_stage_approvals"
    __table_args__ = (
        UniqueConstraint("approval_id", "round", "stage", name="uq_payout_stage_approvals_stage"),
        UniqueConstraint("approval_id", "round", "user_id", name="uq_payout_stage_approvals_user"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    approval_id: Mapped[int] = mapped_column(ForeignKey("payment_approvals.id"), index=True)
    round: Mapped[int] = mapped_column(Integer)
    stage: Mapped[str] = mapped_column(String(20))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    approver_name: Mapped[str] = mapped_column(String(120))
    approver_role: Mapped[str] = mapped_column(String(40))
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Tests build the schema with create_all, so attach the same trigger DDL that production gets
# from schema_upgrades.PAYOUT_STAGES. DDL treats % as a format marker, so the function's is doubled.
_stage_table = PayoutStageApproval.__table__
event.listen(_stage_table, "after_create", DDL(INSERT_ONLY_FUNCTION.replace("%", "%%")).execute_if(dialect="postgresql"))
for _stmt in insert_only_trigger(_stage_table.name):
    event.listen(_stage_table, "after_create", DDL(_stmt).execute_if(dialect="postgresql"))


def _attach_last_paid_at() -> None:
    """``VendorInvoice.last_paid_at`` and ``amount_paid``: when the latest released payout covering
    the bill went out, and the total paid on it by released payouts (0 until the first one).

    Correlated subqueries, so listing bills stays one query. Defined here because they need both
    the bill and the payout tables.
    """
    from sqlalchemy import func, select  # noqa: PLC0415
    from sqlalchemy.orm import column_property  # noqa: PLC0415

    from app.models.vendor import VendorInvoice  # noqa: PLC0415

    VendorInvoice.last_paid_at = column_property(
        select(func.max(PaymentApproval.released_at))
        .join(PayoutAllocation, PayoutAllocation.approval_id == PaymentApproval.id)
        .where(
            PayoutAllocation.vendor_invoice_id == VendorInvoice.id,
            PaymentApproval.status.in_((ApprovalStatus.PAYMENT_RELEASED, ApprovalStatus.PAYMENT_VERIFIED)),
        )
        .correlate_except(PaymentApproval, PayoutAllocation)
        .scalar_subquery(),
        deferred=False,
    )
    VendorInvoice.amount_paid = column_property(
        select(func.coalesce(func.sum(PayoutAllocation.amount), 0.0))
        .join(PaymentApproval, PayoutAllocation.approval_id == PaymentApproval.id)
        .where(
            PayoutAllocation.vendor_invoice_id == VendorInvoice.id,
            PaymentApproval.status.in_((ApprovalStatus.PAYMENT_RELEASED, ApprovalStatus.PAYMENT_VERIFIED)),
        )
        .correlate_except(PaymentApproval, PayoutAllocation)
        .scalar_subquery(),
        deferred=False,
    )


_attach_last_paid_at()
