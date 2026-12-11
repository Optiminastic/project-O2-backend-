from sqlalchemy import Boolean, String, Text, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.mixins import TimestampMixin


class Client(Base, TimestampMixin):
    """A client (or vendor-facing business entity) onboarded via the intake form."""

    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    business_name: Mapped[str] = mapped_column(String(200), index=True)
    legal_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    email: Mapped[str] = mapped_column(String(255))
    # Addresses copied (CC) on the client's invoice emails, comma separated. The column keeps its old name.
    cc_emails: Mapped[str | None] = mapped_column("other_emails", Text, nullable=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    billing_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    gst_number: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # The TAN the client deducts our TDS under: how its entries in our Form 26AS are found.
    tan: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)
    coi: Mapped[str | None] = mapped_column(String(120), nullable=True)  # Certificate of Incorporation
    # MSME (Udyam registered) clients must be paid within 45 days under the MSMED Act.
    msme: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    msme_number: Mapped[str | None] = mapped_column(String(40), nullable=True)
    category: Mapped[str | None] = mapped_column(String(80), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The signed MOU, when uploaded (PDF or image).
    mou_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    mou_name: Mapped[str | None] = mapped_column(String(200), nullable=True)

    # The referral agent who introduced this client. Mandatory: direct clients
    # belong to the in-house agent "Opti" (no commission).
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="SET NULL"))

    agent: Mapped["Agent"] = relationship(back_populates="clients")  # noqa: F821
    invoices: Mapped[list["ClientInvoice"]] = relationship(  # noqa: F821
        back_populates="client", cascade="all, delete-orphan"
    )
