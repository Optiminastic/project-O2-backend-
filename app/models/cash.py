from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.mixins import TimestampMixin

CASH_IN = "IN"  # cash received
CASH_OUT = "OUT"  # cash paid out

# The built-in cash agent for cash moved through the group companies. It earns no commission.
GROUP_CO_CASH_AGENT = "Group Co"


class CashAgent(Base, TimestampMixin):
    """Someone who carries cash: cash receipts and cash outward are each recorded through one.

    Kept apart from referral agents. The commission is a percentage of each cash entry made
    through the agent; the built-in Group Co agent always earns none.
    """

    __tablename__ = "cash_agents"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    commission_rate: Mapped[float] = mapped_column(Float, default=0.0)
    is_group_company: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")


class CashEntry(Base, TimestampMixin):
    """Cash received from a vendor, or cash paid out, through a cash agent, against one or more UPS codes.

    The amount is divided equally over the UPS codes (in paise; see CashEntryLine).
    """

    __tablename__ = "cash_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    direction: Mapped[str] = mapped_column(String(3), index=True)
    entry_date: Mapped[date] = mapped_column(Date, index=True)
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    # The cash agent who carried the cash.
    cash_agent_id: Mapped[int | None] = mapped_column(ForeignKey("cash_agents.id"), nullable=True, index=True)
    # The agent's commission on this entry, as it was when recorded.
    commission_rate: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    commission_amount: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    # Cash receipt: the vendor the cash came from; every UPS code on the entry is that vendor's.
    vendor_id: Mapped[int | None] = mapped_column(ForeignKey("vendors.id"), nullable=True, index=True)
    # Older cash outward entries were paid to a referral agent, before cash agents existed.
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agents.id"), nullable=True, index=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # Cash receipts from a vendor in the cash settlement flow: what the vendor handed the cash
    # agent (received + fee). Null on older receipts and on cash paid out.
    gross_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    # Entries are never deleted: a wrong one is voided with a reason, then replaced.
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    voided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    void_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    replaces_entry_id: Mapped[int | None] = mapped_column(ForeignKey("cash_entries.id"), nullable=True, unique=True)

    @property
    def is_voided(self) -> bool:
        return self.voided_at is not None

    voided_by: Mapped["User | None"] = relationship(foreign_keys=[voided_by_id])  # noqa: F821
    cash_agent: Mapped[CashAgent | None] = relationship()
    vendor: Mapped["Vendor | None"] = relationship()  # noqa: F821
    agent: Mapped["Agent | None"] = relationship()  # noqa: F821
    lines: Mapped[list["CashEntryLine"]] = relationship(
        back_populates="entry", cascade="all, delete-orphan", order_by="CashEntryLine.id"
    )


class CashEntryLine(Base):
    """The share of a cash entry on one UPS code."""

    __tablename__ = "cash_entry_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("cash_entries.id", ondelete="CASCADE"), index=True)
    assignment_id: Mapped[int] = mapped_column(ForeignKey("project_vendor_services.id"), index=True)
    amount: Mapped[float] = mapped_column(Float, default=0.0)

    entry: Mapped[CashEntry] = relationship(back_populates="lines")
    assignment: Mapped["ProjectVendorService"] = relationship()  # noqa: F821
