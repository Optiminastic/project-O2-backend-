from datetime import date

from sqlalchemy import Date, Float, ForeignKey, Integer, String, UniqueConstraint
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
