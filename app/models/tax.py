from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Float, ForeignKey, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.mixins import TimestampMixin


class ClientTdsCertificate(Base, TimestampMixin):
    """A client's Form 16A for one quarter: the TDS they deposited against our PAN.

    It is checked against the TDS recorded on that client's receipts in the quarter. The
    certificate is what lets us claim the credit, so a shortfall is TDS we cannot claim.
    """

    __tablename__ = "client_tds_certificates"
    __table_args__ = (UniqueConstraint("client_id", "financial_year", "quarter", name="uq_client_tds_certificate_quarter"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    # "2026-27"; quarter 1 is April to June, 4 is January to March.
    financial_year: Mapped[str] = mapped_column(String(7))
    quarter: Mapped[int] = mapped_column(Integer)
    certificate_number: Mapped[str] = mapped_column(String(60))
    certificate_date: Mapped[date] = mapped_column(Date)
    # The TDS the certificate says was deposited.
    tds_amount: Mapped[float] = mapped_column(Float)
    file_path: Mapped[str] = mapped_column(String(300))
    file_name: Mapped[str] = mapped_column(String(200))

    client: Mapped["Client"] = relationship()  # noqa: F821


class VendorTdsCertificate(Base, TimestampMixin):
    """The Form 16A we issue a vendor for one quarter: the TDS we deducted from their bills and deposited.

    It is checked against the TDS on that vendor's bills dated in the quarter, and can be emailed
    to the vendor so they can claim the credit.
    """

    __tablename__ = "vendor_tds_certificates"
    __table_args__ = (UniqueConstraint("vendor_id", "financial_year", "quarter", name="uq_vendor_tds_certificate_quarter"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    vendor_id: Mapped[int] = mapped_column(ForeignKey("vendors.id"), index=True)
    # "2026-27"; quarter 1 is April to June, 4 is January to March.
    financial_year: Mapped[str] = mapped_column(String(7))
    quarter: Mapped[int] = mapped_column(Integer)
    certificate_number: Mapped[str] = mapped_column(String(60))
    certificate_date: Mapped[date] = mapped_column(Date)
    # The TDS the certificate says we deducted and deposited.
    tds_amount: Mapped[float] = mapped_column(Float)
    file_path: Mapped[str] = mapped_column(String(300))
    file_name: Mapped[str] = mapped_column(String(200))
    # When it was last emailed to the vendor; None until then.
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    vendor: Mapped["Vendor"] = relationship()  # noqa: F821


class Form26asStatement(Base, TimestampMixin):
    """Optiminastic's own Form 26AS, uploaded for a quarter and read with Sandbox's OCR API.

    A 26AS covers the financial year to the day it is downloaded, so the statement uploaded for
    a quarter holds each deductor's TDS from 1 April to (about) the end of that quarter.
    Only Part I totals per deductor are kept, in ``deductors``.
    """

    __tablename__ = "form_26as_statements"
    __table_args__ = (UniqueConstraint("financial_year", "quarter", name="uq_form_26as_quarter"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # "2026-27"; quarter 1 is April to June, 4 is January to March.
    financial_year: Mapped[str] = mapped_column(String(7))
    quarter: Mapped[int] = mapped_column(Integer)
    # The PAN the statement is for, as read from it.
    pan: Mapped[str | None] = mapped_column(String(10), nullable=True)
    file_path: Mapped[str] = mapped_column(String(300))
    file_name: Mapped[str] = mapped_column(String(200))

    deductors: Mapped[list["Form26asDeductor"]] = relationship(
        back_populates="statement", cascade="all, delete-orphan", order_by="Form26asDeductor.id"
    )


class Form26asDeductor(Base):
    """One deductor in Part I of a Form 26AS: TDS it deducted from us and deposited, year to date."""

    __tablename__ = "form_26as_deductors"

    id: Mapped[int] = mapped_column(primary_key=True)
    statement_id: Mapped[int] = mapped_column(ForeignKey("form_26as_statements.id", ondelete="CASCADE"), index=True)
    tan: Mapped[str] = mapped_column(String(10), index=True)
    name: Mapped[str] = mapped_column(String(200))
    amount_paid: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    tds_deducted: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    tds_deposited: Mapped[Decimal] = mapped_column(Numeric(14, 2))

    statement: Mapped[Form26asStatement] = relationship(back_populates="deductors")
