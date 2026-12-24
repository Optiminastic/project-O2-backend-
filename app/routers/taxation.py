import os
from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.core.deps import require_roles
from app.core.rbac import TAXATION_ROLES
from app.models import (
    Client, ClientInvoice, ClientTdsCertificate, Form26asDeductor, Form26asStatement, Payment, User, Vendor, VendorInvoice,
    VendorTdsCertificate,
)
from app.routers.vendors import DOCUMENT_TYPES, MAX_DOCUMENT_BYTES
from app.schemas.fields import Money
from app.schemas.misc import PaymentReceiptOut
from app.schemas.taxation import (
    CertificateIn,
    ClientTdsCertificateIn,
    ClientTdsCertificateOut,
    ClientTdsRow,
    DepositIn,
    Form26asClientRow,
    Form26asClientWithoutTan,
    Form26asReconciliationOut,
    Form26asStatementOut,
    Form26asUnmatchedRow,
    QuarterIn,
    PurchaseGstRow,
    SalesGstRow,
    TaxSummary,
    VendorForm16aSent,
    VendorTdsCertificateIn,
    VendorTdsCertificateOut,
    VendorTdsRow,
)
from app.services import client_tds_certificates as form16a
from app.services import vendor_tds_certificates as vendor16a
from app.models.mixins import utcnow
from app.services import form_26as
from app.services import storage
from app.services import tax_registers as registers
from app.services.audit import log_action
from app.services.taxation import compute_gst, compute_tds
from app.core.period import Period, month_period

router = APIRouter(prefix="/taxation", tags=["taxation"])


@router.get("/gst/preview")
def gst_preview(taxable_value: float, gst_rate: float = 18.0, is_interstate: bool = False, user: User = Depends(require_roles(*TAXATION_ROLES))):
    """Live GST calculator — used by the invoice form."""
    g = compute_gst(taxable_value, gst_rate, is_interstate)
    return g.__dict__


@router.get("/tds/preview")
def tds_preview(base_amount: float, tds_rate: float, applicable: bool = True, user: User = Depends(require_roles(*TAXATION_ROLES))):
    return {"tds_amount": compute_tds(base_amount, tds_rate, applicable)}


@router.get("/summary", response_model=TaxSummary)
def taxation_summary(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    """The month's tax position: GST to pay after input credit, and TDS on both sides."""
    return registers.tax_summary(db, period)


@router.get("/gst/sales", response_model=list[SalesGstRow])
def gst_sales(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    return registers.sales_register(db, period)


@router.get("/gst/purchases", response_model=list[PurchaseGstRow])
def gst_purchases(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    return registers.purchase_register(db, period)


@router.get("/tds/clients", response_model=list[ClientTdsRow])
def tds_by_clients(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    return registers.client_tds_register(db, period)


@router.get("/tds/vendors", response_model=list[VendorTdsRow])
def tds_on_vendors(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    return registers.vendor_tds_register(db, period)


@router.patch("/client-tds/{payment_id}/certificate", response_model=ClientTdsRow)
def record_tds_certificate(
    payment_id: int,
    payload: CertificateIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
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
    user: User = Depends(require_roles(*TAXATION_ROLES)),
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
    user: User = Depends(require_roles(*TAXATION_ROLES)),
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


# ---------- Form 16A: clients' (checked against their receipts) and the ones we issue vendors ----------

async def _read_form16a(file: UploadFile) -> tuple[bytes, str]:
    """The uploaded certificate's bytes and a safe file name, or 400 for a wrong, empty or large file."""
    if file.content_type not in DOCUMENT_TYPES:
        raise HTTPException(400, "Upload the Form 16A as a PDF or an image (PNG, JPG or WebP).")
    content = await file.read(MAX_DOCUMENT_BYTES + 1)
    if len(content) > MAX_DOCUMENT_BYTES:
        raise HTTPException(400, "The file is larger than 10 MB.")
    if not content:
        raise HTTPException(400, "The file is empty.")
    return content, os.path.basename(file.filename or "form-16a")[:200]


def _serve(file_path: str, file_name: str):
    """A stored file: a redirect to S3, or the local file streamed."""
    url = storage.resolve_url(file_path)
    if url:
        return RedirectResponse(url)
    if not os.path.exists(file_path):
        raise HTTPException(404, "The Form 16A file is missing")
    return FileResponse(file_path, filename=file_name)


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
    user: User = Depends(require_roles(*TAXATION_ROLES)),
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
    tds_amount: Money = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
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
    content, name = await _read_form16a(file)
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
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    cert = _certificate(db, certificate_id)
    return _serve(cert.file_path, cert.file_name)


@router.delete("/client-tds-certificates/{certificate_id}", status_code=204)
def remove_client_tds_certificate(
    certificate_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    """Remove a Form 16A (recorded against the wrong client or quarter) and clear it from the receipts."""
    cert = _certificate(db, certificate_id)
    form16a.unmark_receipts(db, cert)
    log_action(db, user, "Removed client Form 16A", "Client", cert.client_id, cert.certificate_number)
    db.delete(cert)
    db.commit()


# ---------- The Form 16A we issue vendors, checked against their bills ----------

VENDOR_16A_AUDIT = {
    vendor16a.Delivery.SENT: "Emailed vendor Form 16A",
    vendor16a.Delivery.NOT_SET_UP: "Vendor Form 16A email not sent (email not set up)",
    vendor16a.Delivery.FAILED: "Vendor Form 16A email failed to send",
}


def _vendor_certificate_out(cert: VendorTdsCertificate, comparison: vendor16a.Comparison) -> VendorTdsCertificateOut:
    return VendorTdsCertificateOut(
        id=cert.id,
        vendor_id=cert.vendor_id,
        vendor_name=cert.vendor.business_name,
        vendor_email=cert.vendor.email,
        financial_year=cert.financial_year,
        quarter=cert.quarter,
        certificate_number=cert.certificate_number,
        certificate_date=cert.certificate_date,
        tds_amount=cert.tds_amount,
        file_name=cert.file_name,
        emailed_at=cert.emailed_at,
        recorded_tds=comparison.recorded_tds,
        bills=comparison.bills,
        difference=round(cert.tds_amount - comparison.recorded_tds, 2),
        status=comparison.status(cert.tds_amount),
    )


def _vendor_certificate(db: Session, certificate_id: int) -> VendorTdsCertificate:
    cert = db.get(VendorTdsCertificate, certificate_id)
    if not cert:
        raise HTTPException(404, "Form 16A not found")
    return cert


@router.get("/vendor-tds-certificates", response_model=list[VendorTdsCertificateOut])
def list_vendor_tds_certificates(
    financial_year: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    """The Form 16A we issued vendors, newest quarter first, each compared with the TDS on the vendor's bills.

    Statutory, so every vendor is listed, group companies included (as in the tax registers).
    """
    q = db.query(VendorTdsCertificate).options(joinedload(VendorTdsCertificate.vendor))
    if financial_year:
        q = q.filter(VendorTdsCertificate.financial_year == financial_year)
    certs = q.order_by(
        VendorTdsCertificate.financial_year.desc(), VendorTdsCertificate.quarter.desc(), VendorTdsCertificate.id.desc()
    ).all()
    comparisons = vendor16a.compare(db, certs)
    return [_vendor_certificate_out(c, comparisons[c.id]) for c in certs]


@router.post("/vendor-tds-certificates", response_model=VendorTdsCertificateOut, status_code=201)
async def upload_vendor_tds_certificate(
    vendor_id: int = Form(...),
    financial_year: str = Form(...),
    quarter: int = Form(...),
    certificate_number: str = Form(...),
    certificate_date: date = Form(...),
    tds_amount: Money = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    """Record the Form 16A we issued a vendor for a quarter, with the certificate file (PDF or image)."""
    try:
        data = VendorTdsCertificateIn(
            vendor_id=vendor_id, financial_year=financial_year, quarter=quarter,
            certificate_number=certificate_number, certificate_date=certificate_date, tds_amount=tds_amount,
        )
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False, include_context=False)) from exc
    vendor = db.get(Vendor, data.vendor_id)
    if not vendor:
        raise HTTPException(404, "Vendor not found")
    period = form16a.quarter_period(data.financial_year, data.quarter)
    if data.certificate_date < period.start:
        raise HTTPException(400, "The certificate date is before the quarter it covers.")
    exists = db.query(VendorTdsCertificate).filter_by(
        vendor_id=vendor.id, financial_year=data.financial_year, quarter=data.quarter
    ).first()
    if exists:
        raise HTTPException(
            409, f"A Form 16A for {vendor.business_name}, Q{data.quarter} {data.financial_year} is already recorded. Remove it first."
        )
    content, name = await _read_form16a(file)
    cert = VendorTdsCertificate(**data.model_dump(), file_path=storage.save(content, name, file.content_type), file_name=name)
    db.add(cert)
    db.flush()
    log_action(db, user, "Recorded vendor Form 16A", "Vendor", vendor.id, f"{cert.certificate_number} Q{cert.quarter} {cert.financial_year}")
    db.commit()
    db.refresh(cert)
    return _vendor_certificate_out(cert, vendor16a.compare(db, [cert])[cert.id])


@router.get("/vendor-tds-certificates/{certificate_id}/file")
def download_vendor_tds_certificate(
    certificate_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    cert = _vendor_certificate(db, certificate_id)
    return _serve(cert.file_path, cert.file_name)


@router.post("/vendor-tds-certificates/{certificate_id}/send", response_model=VendorForm16aSent)
def send_vendor_tds_certificate(
    certificate_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    """Email the Form 16A to the vendor, record when, and audit it."""
    cert = _vendor_certificate(db, certificate_id)
    try:
        content = storage.read(cert.file_path)
    except FileNotFoundError:
        raise HTTPException(404, "The Form 16A file is missing") from None
    mime = "application/pdf" if cert.file_name.lower().endswith(".pdf") else "application/octet-stream"
    delivery = vendor16a.send_to_vendor(cert, content, mime)
    if delivery == vendor16a.Delivery.SENT:
        cert.emailed_at = utcnow()
    log_action(db, user, VENDOR_16A_AUDIT[delivery], "Vendor", cert.vendor_id, f"{cert.certificate_number} to {cert.vendor.email}")
    db.commit()
    return VendorForm16aSent(to_email=cert.vendor.email, emailed=delivery == vendor16a.Delivery.SENT,
                             failed=delivery == vendor16a.Delivery.FAILED)


@router.delete("/vendor-tds-certificates/{certificate_id}", status_code=204)
def remove_vendor_tds_certificate(
    certificate_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    """Remove a vendor's Form 16A recorded against the wrong vendor or quarter."""
    cert = _vendor_certificate(db, certificate_id)
    log_action(db, user, "Removed vendor Form 16A", "Vendor", cert.vendor_id, cert.certificate_number)
    db.delete(cert)
    db.commit()


# ---------- Optiminastic's Form 26AS, matched against clients' TDS ----------

FORM_26AS_TYPES = ("application/pdf",)


def _statement_out(statement: Form26asStatement) -> Form26asStatementOut:
    return Form26asStatementOut(
        id=statement.id, financial_year=statement.financial_year, quarter=statement.quarter, pan=statement.pan,
        file_name=statement.file_name, deductors=len(statement.deductors), created_at=statement.created_at,
    )


def _statement(db: Session, statement_id: int) -> Form26asStatement:
    statement = db.get(Form26asStatement, statement_id)
    if not statement:
        raise HTTPException(404, "Form 26AS not found")
    return statement


def _money(value) -> float | None:
    return None if value is None else float(value)


@router.get("/form-26as", response_model=list[Form26asStatementOut])
def list_form_26as(
    financial_year: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    """Our uploaded Form 26AS statements, newest quarter first."""
    q = db.query(Form26asStatement).options(joinedload(Form26asStatement.deductors))
    if financial_year:
        q = q.filter(Form26asStatement.financial_year == financial_year)
    rows = q.order_by(Form26asStatement.financial_year.desc(), Form26asStatement.quarter.desc()).all()
    return [_statement_out(s) for s in rows]


@router.post("/form-26as", response_model=Form26asStatementOut, status_code=201)
async def upload_form_26as(
    financial_year: str = Form(...),
    quarter: int = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    """Upload Optiminastic's Form 26AS (PDF from TRACES) for a quarter; it is read with Sandbox."""
    try:
        data = QuarterIn(financial_year=financial_year, quarter=quarter)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False, include_context=False)) from exc
    exists = db.query(Form26asStatement).filter_by(financial_year=data.financial_year, quarter=data.quarter).first()
    if exists:
        raise HTTPException(409, f"A Form 26AS for Q{data.quarter} {data.financial_year} is already uploaded. Remove it first.")
    if file.content_type not in FORM_26AS_TYPES:
        raise HTTPException(400, "Upload the Form 26AS as the PDF downloaded from TRACES.")
    content = await file.read(MAX_DOCUMENT_BYTES + 1)
    if len(content) > MAX_DOCUMENT_BYTES:
        raise HTTPException(400, "The file is larger than 10 MB.")
    if not content:
        raise HTTPException(400, "The file is empty.")
    name = os.path.basename(file.filename or "form-26as.pdf")[:200]
    try:
        parsed = form_26as.read(content, name, data.financial_year)
    except form_26as.Form26asUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except form_26as.Form26asUnreadable as exc:
        raise HTTPException(422, str(exc)) from exc
    problem = form_26as.statement_problem(parsed, data.financial_year)
    if problem:
        raise HTTPException(400, problem)
    statement = Form26asStatement(
        financial_year=data.financial_year, quarter=data.quarter, pan=parsed.pan,
        file_path=storage.save(content, name, file.content_type), file_name=name,
        deductors=[Form26asDeductor(tan=d.tan, name=d.name, amount_paid=d.amount_paid, tds_deducted=d.tds_deducted,
                                    tds_deposited=d.tds_deposited) for d in parsed.deductors],
    )
    db.add(statement)
    db.flush()
    log_action(db, user, "Uploaded Form 26AS", "Form26asStatement", statement.id,
               f"Q{statement.quarter} {statement.financial_year}, {len(statement.deductors)} deductors")
    db.commit()
    db.refresh(statement)
    return _statement_out(statement)


@router.get("/form-26as/{statement_id}/reconciliation", response_model=Form26asReconciliationOut)
def form_26as_reconciliation(
    statement_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    """Per client: TDS on our receipts vs TDS deposited under its TAN, year to the quarter's end."""
    statement = _statement(db, statement_id)
    result = form_26as.reconcile(db, statement)
    return Form26asReconciliationOut(
        statement=_statement_out(statement),
        clients=[
            Form26asClientRow(
                client_id=m.client_id, client_name=m.client_name, tan=m.tan, receipts_tds=float(m.receipts_tds),
                deposited_tds=_money(m.deposited_tds), difference=float(m.difference), status=m.status,
                quarter_receipts_tds=float(m.quarter_receipts_tds), quarter_deposited_tds=_money(m.quarter_deposited_tds),
            )
            for m in result.clients
        ],
        unmatched=[
            Form26asUnmatchedRow(tan=d.tan, name=d.name, amount_paid=float(d.amount_paid),
                                 tds_deducted=float(d.tds_deducted), tds_deposited=float(d.tds_deposited))
            for d in result.unmatched
        ],
        clients_without_tan=[
            Form26asClientWithoutTan(client_id=c.client_id, client_name=c.client_name, receipts_tds=float(c.receipts_tds))
            for c in result.without_tan
        ],
    )


@router.get("/form-26as/{statement_id}/file")
def download_form_26as(
    statement_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    statement = _statement(db, statement_id)
    url = storage.resolve_url(statement.file_path)
    if url:
        return RedirectResponse(url)
    if not os.path.exists(statement.file_path):
        raise HTTPException(404, "The Form 26AS file is missing")
    return FileResponse(statement.file_path, filename=statement.file_name)


@router.delete("/form-26as/{statement_id}", status_code=204)
def remove_form_26as(
    statement_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*TAXATION_ROLES)),
):
    """Remove a Form 26AS (uploaded for the wrong quarter, or to upload a newer one)."""
    statement = _statement(db, statement_id)
    log_action(db, user, "Removed Form 26AS", "Form26asStatement", statement.id,
               f"Q{statement.quarter} {statement.financial_year}")
    db.delete(statement)
    db.commit()
