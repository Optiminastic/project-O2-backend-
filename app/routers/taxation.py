import os
from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.core.deps import require_roles
from app.core.rbac import NON_EXEC
from app.models import Client, ClientInvoice, ClientTdsCertificate, VendorInvoice, Payment, User
from app.routers.vendors import DOCUMENT_TYPES, MAX_DOCUMENT_BYTES
from app.schemas.misc import PaymentReceiptOut
from app.schemas.taxation import (
    CertificateIn,
    ClientTdsCertificateIn,
    ClientTdsCertificateOut,
    ClientTdsRow,
    DepositIn,
    PurchaseGstRow,
    SalesGstRow,
    TaxSummary,
    VendorTdsRow,
)
from app.services import client_tds_certificates as form16a
from app.services import storage
from app.services import tax_registers as registers
from app.services.audit import log_action
from app.services.taxation import compute_gst, compute_tds
from app.core.period import Period, month_period

router = APIRouter(prefix="/taxation", tags=["taxation"])


@router.get("/gst/preview")
def gst_preview(taxable_value: float, gst_rate: float = 18.0, is_interstate: bool = False, user: User = Depends(require_roles(*NON_EXEC))):
    """Live GST calculator — used by the invoice form."""
    g = compute_gst(taxable_value, gst_rate, is_interstate)
    return g.__dict__


@router.get("/tds/preview")
def tds_preview(base_amount: float, tds_rate: float, applicable: bool = True, user: User = Depends(require_roles(*NON_EXEC))):
    return {"tds_amount": compute_tds(base_amount, tds_rate, applicable)}


@router.get("/summary", response_model=TaxSummary)
def taxation_summary(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    """The month's tax position: GST to pay after input credit, and TDS on both sides."""
    return registers.tax_summary(db, period)


@router.get("/gst/sales", response_model=list[SalesGstRow])
def gst_sales(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    return registers.sales_register(db, period)


@router.get("/gst/purchases", response_model=list[PurchaseGstRow])
def gst_purchases(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    return registers.purchase_register(db, period)


@router.get("/tds/clients", response_model=list[ClientTdsRow])
def tds_by_clients(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    return registers.client_tds_register(db, period)


@router.get("/tds/vendors", response_model=list[VendorTdsRow])
def tds_on_vendors(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    return registers.vendor_tds_register(db, period)


@router.patch("/client-tds/{payment_id}/certificate", response_model=ClientTdsRow)
def record_tds_certificate(
    payment_id: int,
    payload: CertificateIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    """Record (or clear) the client's Form 16A for the TDS deducted from this payment."""
    payment = db.get(Payment, payment_id)
    if not payment or payment.tds_deducted <= 0:
        raise HTTPException(404, "No TDS was deducted from this payment")
    payment.tds_certificate_number = payload.certificate_number
    payment.tds_certificate_date = payload.certificate_date
    action = "Recorded TDS certificate" if payload.certificate_number else "Cleared TDS certificate"
    log_action(db, user, action, "ClientInvoice", payment.invoice_id, payload.certificate_number)
    db.commit()
    return registers.client_tds_row(payment)


@router.patch("/vendor-tds/{vendor_invoice_id}/deposit", response_model=VendorTdsRow)
def record_tds_deposit(
    vendor_invoice_id: int,
    payload: DepositIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    """Record (or clear) the deposit of TDS deducted from a vendor bill."""
    bill = db.get(VendorInvoice, vendor_invoice_id)
    if not bill or bill.tds_amount <= 0:
        raise HTTPException(404, "No TDS was deducted from this vendor invoice")
    if payload.deposited_on and payload.deposited_on < bill.invoice_date:
        raise HTTPException(400, "The deposit date is before the vendor invoice date.")
    bill.tds_deposited_on = payload.deposited_on
    bill.tds_challan_number = payload.challan_number
    action = "Recorded TDS deposit" if payload.challan_number else "Cleared TDS deposit"
    log_action(db, user, action, "VendorInvoice", bill.id, payload.challan_number)
    db.commit()
    return registers.vendor_tds_row(bill)


@router.get("/receipts", response_model=list[PaymentReceiptOut])
def receipts(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    """Ledger of client payments received (by payment date), newest first."""
    q = db.query(Payment).join(ClientInvoice, Payment.invoice_id == ClientInvoice.id)
    if period:
        q = q.filter(period.dates(Payment.payment_date))
    rows = q.order_by(Payment.payment_date.desc(), Payment.id.desc()).all()
    return [
        PaymentReceiptOut(
            id=p.id,
            invoice_id=p.invoice_id,
            invoice_number=p.invoice.invoice_number,
            proforma_number=p.invoice.proforma_number,
            client_id=p.invoice.client_id,
            amount=p.amount,
            payment_date=p.payment_date,
            payment_mode=p.payment_mode,
            bank_name=p.bank_name,
            bank_reference=p.bank_reference,
            tds_deducted=p.tds_deducted,
            gst_component=p.gst_component,
            remarks=p.remarks,
        )
        for p in rows
    ]


# ---------- Clients' Form 16A, checked against their receipts ----------

def _certificate_out(cert: ClientTdsCertificate, comparison: form16a.Comparison) -> ClientTdsCertificateOut:
    return ClientTdsCertificateOut(
        id=cert.id,
        client_id=cert.client_id,
        client_name=cert.client.business_name,
        financial_year=cert.financial_year,
        quarter=cert.quarter,
        certificate_number=cert.certificate_number,
        certificate_date=cert.certificate_date,
        tds_amount=cert.tds_amount,
        file_name=cert.file_name,
        recorded_tds=comparison.recorded_tds,
        receipts=comparison.receipts,
        difference=round(cert.tds_amount - comparison.recorded_tds, 2),
        status=comparison.status(cert.tds_amount),
    )


def _certificate(db: Session, certificate_id: int) -> ClientTdsCertificate:
    cert = db.get(ClientTdsCertificate, certificate_id)
    if not cert:
        raise HTTPException(404, "Form 16A not found")
    return cert


@router.get("/client-tds-certificates", response_model=list[ClientTdsCertificateOut])
def list_client_tds_certificates(
    financial_year: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    """Clients' Form 16A, newest quarter first, each compared with the TDS on the client's receipts."""
    q = db.query(ClientTdsCertificate).options(joinedload(ClientTdsCertificate.client))
    if financial_year:
        q = q.filter(ClientTdsCertificate.financial_year == financial_year)
    certs = q.order_by(
        ClientTdsCertificate.financial_year.desc(), ClientTdsCertificate.quarter.desc(), ClientTdsCertificate.id.desc()
    ).all()
    comparisons = form16a.compare(db, certs)
    return [_certificate_out(c, comparisons[c.id]) for c in certs]


@router.post("/client-tds-certificates", response_model=ClientTdsCertificateOut, status_code=201)
async def upload_client_tds_certificate(
    client_id: int = Form(...),
    financial_year: str = Form(...),
    quarter: int = Form(...),
    certificate_number: str = Form(...),
    certificate_date: date = Form(...),
    tds_amount: float = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    """Record a client's Form 16A for a quarter, with the certificate file (PDF or image)."""
    try:
        data = ClientTdsCertificateIn(
            client_id=client_id, financial_year=financial_year, quarter=quarter,
            certificate_number=certificate_number, certificate_date=certificate_date, tds_amount=tds_amount,
        )
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False, include_context=False)) from exc
    client = db.get(Client, data.client_id)
    if not client:
        raise HTTPException(404, "Client not found")
    period = form16a.quarter_period(data.financial_year, data.quarter)
    if data.certificate_date < period.start:
        raise HTTPException(400, "The certificate date is before the quarter it covers.")
    exists = db.query(ClientTdsCertificate).filter_by(
        client_id=client.id, financial_year=data.financial_year, quarter=data.quarter
    ).first()
    if exists:
        raise HTTPException(
            409, f"A Form 16A for {client.business_name}, Q{data.quarter} {data.financial_year} is already recorded. Remove it first."
        )
    if file.content_type not in DOCUMENT_TYPES:
        raise HTTPException(400, "Upload the Form 16A as a PDF or an image (PNG, JPG or WebP).")
    content = await file.read(MAX_DOCUMENT_BYTES + 1)
    if len(content) > MAX_DOCUMENT_BYTES:
        raise HTTPException(400, "The file is larger than 10 MB.")
    if not content:
        raise HTTPException(400, "The file is empty.")
    name = os.path.basename(file.filename or "form-16a")[:200]
    cert = ClientTdsCertificate(**data.model_dump(), file_path=storage.save(content, name, file.content_type), file_name=name)
    db.add(cert)
    db.flush()
    form16a.mark_receipts(db, cert)
    log_action(db, user, "Recorded client Form 16A", "Client", client.id, f"{cert.certificate_number} Q{cert.quarter} {cert.financial_year}")
    db.commit()
    db.refresh(cert)
    return _certificate_out(cert, form16a.compare(db, [cert])[cert.id])


@router.get("/client-tds-certificates/{certificate_id}/file")
def download_client_tds_certificate(
    certificate_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    cert = _certificate(db, certificate_id)
    url = storage.resolve_url(cert.file_path)
    if url:
        return RedirectResponse(url)
    if not os.path.exists(cert.file_path):
        raise HTTPException(404, "The Form 16A file is missing")
    return FileResponse(cert.file_path, filename=cert.file_name)


@router.delete("/client-tds-certificates/{certificate_id}", status_code=204)
def remove_client_tds_certificate(
    certificate_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*NON_EXEC)),
):
    """Remove a Form 16A (recorded against the wrong client or quarter) and clear it from the receipts."""
    cert = _certificate(db, certificate_id)
    form16a.unmark_receipts(db, cert)
    log_action(db, user, "Removed client Form 16A", "Client", cert.client_id, cert.certificate_number)
    db.delete(cert)
    db.commit()
