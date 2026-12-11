import logging

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import or_
from sqlalchemy.orm import Session, selectinload

from app.core.deps import get_current_user, require_roles
from app.core.period import Period, month_period
from app.core.rbac import NON_EXEC
from app.database import get_db
from app.models import Client, ClientInvoice, Project, ProjectVendor, ProjectVendorService, User, Vendor, VendorInvoice
from app.models.mixins import utcnow
from app.schemas.project import (
    MouSent,
    ProjectClientInvoiceOut,
    ProjectCreate,
    ProjectDetail,
    ProjectOut,
    ProjectUpdate,
    ProjectVendorIn,
    ProjectVendorInvoiceOut,
    ProjectVendorServicesIn,
    WorkOrderSent,
)
from app.services import projects as rules
from app.services.audit import log_action
from app.services.client_mou import (
    MouDelivery, mou_filename, mou_recipients, render_client_mou_pdf, send_client_mou_email,
)
from app.services.group_companies import RESTRICTED_NAME, assert_may_manage, masked_name, sees_group_companies
from app.services.service_catalog import usable_services
from app.services.email import send_work_order_email
from app.services.invoice_workflow import format_inr
from app.services.work_order import render_work_order_pdf, work_order_filename

router = APIRouter(prefix="/projects", tags=["projects"])
logger = logging.getLogger(__name__)

# Creating or changing a project commits spending, so executives can only view.
EDIT_ROLES = NON_EXEC


def _load(db: Session, project_id: int) -> Project:
    project = (
        db.query(Project)
        .options(
            selectinload(Project.vendors).selectinload(ProjectVendor.vendor),
            selectinload(Project.vendors).selectinload(ProjectVendor.services).selectinload(ProjectVendorService.service),
            selectinload(Project.client),
            selectinload(Project.services),
        )
        .filter(Project.id == project_id)
        .first()
    )
    if not project:
        raise HTTPException(404, "Project not found")
    return project


def _masked(view: ProjectOut, user: User) -> ProjectOut:
    """A group company on the project shows its cost but not who it is, except to the CFO and CEO."""
    if not sees_group_companies(user):
        for v in view.vendors:
            if v.is_group_company:
                v.vendor_name, v.vendor_email = RESTRICTED_NAME, ""
    return view


def _terms(services) -> tuple:
    """A vendor's assignment, comparable whether it came from the database or a request."""
    return tuple(sorted((s.service_id, s.agreed_cost) for s in services))


def _guard_group_vendors(
    db: Session, project: Project | None, incoming: list[ProjectVendorIn], user: User, only: int | None = None
) -> None:
    """Only the CFO and CEO add, change or remove a group company on a project.

    ``only`` limits the check to one vendor, for a change to just that vendor.
    """
    if sees_group_companies(user):
        return
    before = {pv.vendor_id: _terms(pv.services) for pv in (project.vendors if project else [])
              if pv.vendor.is_group_company and (only is None or pv.vendor_id == only)}
    ids = [v.vendor_id for v in incoming]
    group_ids = {v.id for v in db.query(Vendor).filter(Vendor.id.in_(ids), Vendor.is_group_company.is_(True))} if ids else set()
    after = {v.vendor_id: _terms(v.services) for v in incoming if v.vendor_id in group_ids}
    if after != before:
        assert_may_manage(user, True)


def _detail(db: Session, project: Project, user: User) -> ProjectDetail:
    (view,) = rules.project_views(db, [project])
    view = _masked(view, user)
    names = {pv.vendor_id: masked_name(pv.vendor, user) for pv in project.vendors}
    invoices = (
        db.query(VendorInvoice)
        .filter(VendorInvoice.project_id == project.id)
        .order_by(VendorInvoice.invoice_date.desc(), VendorInvoice.id.desc())
        .all()
    )
    client_invoices = (
        db.query(ClientInvoice)
        .filter(ClientInvoice.project_id == project.id)
        .order_by(ClientInvoice.created_at.desc())
        .all()
    )
    return ProjectDetail(
        **view.model_dump(),
        mou_sent_at=project.mou_sent_at,
        client_invoices=[ProjectClientInvoiceOut.model_validate(i) for i in client_invoices],
        vendor_invoices=[
            ProjectVendorInvoiceOut(
                id=i.id,
                vendor_id=i.vendor_id,
                vendor_name=names.get(i.vendor_id, ""),
                invoice_number=i.invoice_number,
                invoice_date=i.invoice_date,
                invoice_amount=i.invoice_amount,
                net_payable=i.net_payable,
                status=i.status.value,
            )
            for i in invoices
        ],
    )


def _require_client(db: Session, client_id: int) -> None:
    if not db.get(Client, client_id):
        raise HTTPException(404, "Client not found")


@router.get("", response_model=list[ProjectOut])
def list_projects(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    q = db.query(Project).options(
        selectinload(Project.vendors).selectinload(ProjectVendor.vendor),
        selectinload(Project.vendors).selectinload(ProjectVendor.services).selectinload(ProjectVendorService.service),
        selectinload(Project.client),
        selectinload(Project.services),
    )
    if period:
        # Running at any point in the month: started before it ends and not finished before it starts.
        q = q.filter(
            or_(Project.start_date.is_(None), Project.start_date < period.end),
            or_(Project.end_date.is_(None), Project.end_date >= period.start),
        )
    return [_masked(v, user) for v in rules.project_views(db, q.order_by(Project.created_at.desc()).all())]


@router.post("", response_model=ProjectDetail, status_code=201)
def create_project(
    payload: ProjectCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDIT_ROLES)),
):
    _require_client(db, payload.client_id)
    services = usable_services(db, payload.service_ids)
    start = rules.month_start(payload.start_date)
    rules.assert_dates(start, payload.end_date)
    rules.assert_budget_within_contract(payload.budget, payload.contract_value)
    if payload.code:
        rules.assert_code_free(db, payload.code)

    project = Project(
        **payload.model_dump(exclude={"vendors", "service_ids", "service_id", "code", "start_date"}),
        code=payload.code or rules.next_project_code(db),
        start_date=start,
        created_by_id=user.id,
    )
    rules.set_services(project, services)
    project.expected_report_date = payload.expected_report_date or rules.default_report_date(start)
    _guard_group_vendors(db, None, payload.vendors, user)
    rules.replace_vendors(db, project, payload.vendors)
    db.add(project)
    db.flush()
    log_action(db, user, "Created project", "Project", project.id, f"{project.code} {project.title}")
    db.commit()
    mou_note = _send_mou_on_create(db, _load(db, project.id), user)
    detail = _detail(db, _load(db, project.id), user)
    detail.mou_note = mou_note
    return detail


# The audit entry for each outcome of an MOU email.
MOU_AUDIT_ACTIONS = {
    MouDelivery.SENT: "Emailed client MOU",
    MouDelivery.NOT_SET_UP: "Client MOU email not sent (email not set up)",
    MouDelivery.FAILED: "Client MOU email failed to send",
}
# What the user is told on create when the MOU did not go out.
MOU_CREATE_NOTES = {
    MouDelivery.NOT_SET_UP: (
        "The project is saved, but its MOU was not emailed because email is not set up. Send it from the project page."
    ),
    MouDelivery.FAILED: (
        "The project is saved, but sending its MOU email failed. Try sending it again from the project page."
    ),
}
MOU_SENT_NOT_RECORDED_NOTE = (
    "The project is saved and its MOU was emailed to the client, but the time it was sent could not be recorded."
)


def _send_mou_on_create(db: Session, project: Project, user: User) -> str | None:
    """Email the client its MOU for a project just created. A failure never undoes the project.

    Returns a note for the user when the MOU did not go out (or went out but was not recorded), else None.
    """
    try:
        delivery, to_email, _ = _deliver_mou(project)
    except Exception as exc:  # noqa: BLE001 - the project is saved; report, do not fail the request
        reason = exc.detail if isinstance(exc, HTTPException) else "the email could not be sent"
        if not isinstance(exc, HTTPException):
            logger.exception("Client MOU email failed for project %s", project.id)
        _audit_mou_not_sent(db, project, user, reason)
        return f"The project is saved, but its MOU was not sent: {reason} Send it from the project page."
    try:
        _record_mou(db, project, user, delivery, to_email)
    except Exception:  # noqa: BLE001 - the email's outcome stands even if saving its record fails
        db.rollback()
        logger.exception("Recording the client MOU email failed for project %s", project.id)
        if delivery == MouDelivery.SENT:
            return MOU_SENT_NOT_RECORDED_NOTE
    return MOU_CREATE_NOTES.get(delivery)


def _audit_mou_not_sent(db: Session, project: Project, user: User, reason: str) -> None:
    """Audit an MOU that could not be sent on create. Best effort: never fails the request."""
    try:
        db.rollback()
        log_action(db, user, "Client MOU not sent on project creation", "Project", project.id,
                   f"{project.code}: {reason}")
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Auditing the unsent client MOU failed for project %s", project.id)


def _deliver_mou(project: Project) -> tuple[MouDelivery, str, list[str]]:
    """Render the project's MOU and email it to the client and its CC list. Writes nothing."""
    pdf = render_client_mou_pdf(project)
    to_email, cc = mou_recipients(project)
    return send_client_mou_email(project, pdf), to_email, cc


def _record_mou(db: Session, project: Project, user: User, delivery: MouDelivery, to_email: str) -> None:
    """Record when the MOU went out, and audit what happened. Commits."""
    if delivery == MouDelivery.SENT:
        project.mou_sent_at = utcnow()
    log_action(db, user, MOU_AUDIT_ACTIONS[delivery], "Project", project.id, f"{project.code} to {to_email}")
    db.commit()


def _email_mou(db: Session, project: Project, user: User) -> MouSent:
    """Email the project's MOU to the client and its CC list, record when, and audit it. Commits."""
    delivery, to_email, cc = _deliver_mou(project)
    _record_mou(db, project, user, delivery, to_email)
    return MouSent(to_email=to_email, cc=cc, emailed=delivery == MouDelivery.SENT,
                   failed=delivery == MouDelivery.FAILED)


@router.get("/{project_id}", response_model=ProjectDetail)
def get_project(project_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return _detail(db, _load(db, project_id), user)


@router.patch("/{project_id}", response_model=ProjectDetail)
def update_project(
    project_id: int,
    payload: ProjectUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDIT_ROLES)),
):
    project = _load(db, project_id)
    changes = payload.model_dump(exclude_unset=True, exclude={"vendors", "service_ids", "service_id"})
    # A project always has a code, title and client; an explicit null leaves them as they are.
    for required in ("code", "title", "client_id", "budget", "contract_value", "status"):
        if changes.get(required, ...) is None:
            changes.pop(required)
    if "start_date" in changes:
        changes["start_date"] = rules.month_start(changes["start_date"])
    if "client_id" in changes:
        _require_client(db, changes["client_id"])
    if payload.service_ids is not None:
        kept = {s.id for s in project.services}
        # A service already on the project stays usable even if since deactivated.
        new_ids = [sid for sid in payload.service_ids if sid not in kept]
        added = usable_services(db, new_ids) if new_ids else []
        by_id = {s.id: s for s in [*project.services, *added]}
        if payload.vendors is None:
            rules.assert_services_not_assigned(project, payload.service_ids)
        rules.set_services(project, [by_id[sid] for sid in dict.fromkeys(payload.service_ids)])
    if "code" in changes:
        rules.assert_code_free(db, changes["code"], exclude_id=project.id)
    rules.assert_dates(changes.get("start_date", project.start_date), changes.get("end_date", project.end_date))
    budget = changes.get("budget", project.budget)
    contract_value = changes.get("contract_value", project.contract_value)
    # Checked only on a real change, so a project already over budget can still have its name or dates edited.
    if rules.money_changed(budget, project.budget) or rules.money_changed(contract_value, project.contract_value):
        rules.assert_budget_within_contract(budget, contract_value)

    for field, value in changes.items():
        setattr(project, field, value)
    moved_start = "start_date" in changes and "expected_report_date" not in changes
    if moved_start or not project.expected_report_date:
        project.expected_report_date = rules.default_report_date(project.start_date)
    if payload.vendors is not None:
        _guard_group_vendors(db, project, payload.vendors, user)
        rules.replace_vendors(db, project, payload.vendors)
    log_action(db, user, "Updated project", "Project", project.id, project.code)
    db.commit()
    return _detail(db, _load(db, project.id), user)


@router.delete("/{project_id}", status_code=204)
def delete_project(
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDIT_ROLES)),
):
    project = _load(db, project_id)
    if rules.has_vendor_invoices(db, project.id):
        raise HTTPException(409, "Vendors have already invoiced this project, so it cannot be deleted.")
    if rules.has_client_invoices(db, project.id):
        raise HTTPException(409, "This project has client invoices, so it cannot be deleted.")
    log_action(db, user, "Deleted project", "Project", project.id, f"{project.code} {project.title}")
    db.delete(project)
    db.commit()
    return Response(status_code=204)


# ---------- Vendors and the services they deliver ----------

def _vendor(db: Session, vendor_id: int) -> Vendor:
    vendor = db.get(Vendor, vendor_id)
    if not vendor:
        raise HTTPException(404, "Vendor not found")
    return vendor


@router.put("/{project_id}/vendors/{vendor_id}", response_model=ProjectDetail)
def assign_vendor(
    project_id: int,
    vendor_id: int,
    payload: ProjectVendorServicesIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDIT_ROLES)),
):
    """Put a vendor on the project for these services, or change the services of one already on it.

    Each newly assigned service gets its permanent code; a kept one keeps its code.
    """
    project = _load(db, project_id)
    vendor = _vendor(db, vendor_id)
    incoming = ProjectVendorIn(vendor_id=vendor_id, services=payload.services)
    _guard_group_vendors(db, project, [incoming], user, only=vendor_id)
    is_new = all(pv.vendor_id != vendor_id for pv in project.vendors)
    pv = rules.assign_vendor(db, project, vendor, payload.services)
    db.flush()
    codes = ", ".join(line.code for line in pv.services)
    log_action(db, user, "Assigned vendor to project" if is_new else "Changed vendor's services on project",
               "Project", project.id, f"{vendor.business_name}: {codes}")
    db.commit()
    return _detail(db, _load(db, project.id), user)


@router.delete("/{project_id}/vendors/{vendor_id}", response_model=ProjectDetail)
def remove_vendor(
    project_id: int,
    vendor_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDIT_ROLES)),
):
    project = _load(db, project_id)
    pv = rules.project_vendor(project, vendor_id)
    assert_may_manage(user, pv.vendor.is_group_company)
    rules.remove_vendor(db, project, pv)
    log_action(db, user, "Removed vendor from project", "Project", project.id, pv.vendor.business_name)
    db.commit()
    return _detail(db, _load(db, project.id), user)


# ---------- Work orders ----------

def _work_order(db: Session, project_id: int, vendor_id: int, user: User) -> tuple[Project, ProjectVendor, bytes]:
    project = _load(db, project_id)
    pv = rules.project_vendor(project, vendor_id)
    assert_may_manage(user, pv.vendor.is_group_company)
    rules.ensure_work_order_number(db, pv)
    return project, pv, render_work_order_pdf(project, pv)


@router.get("/{project_id}/vendors/{vendor_id}/work-order.pdf")
def download_work_order(
    project_id: int,
    vendor_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDIT_ROLES)),
):
    """The vendor's work order. The first download gives it its permanent WO number."""
    project, pv, pdf = _work_order(db, project_id, vendor_id, user)
    log_action(db, user, "Downloaded work order", "Project", project.id, pv.work_order_number)
    db.commit()
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{work_order_filename(pv)}"'},
    )


@router.post("/{project_id}/vendors/{vendor_id}/work-order/send", response_model=WorkOrderSent)
def send_work_order(
    project_id: int,
    vendor_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDIT_ROLES)),
):
    project, pv, pdf = _work_order(db, project_id, vendor_id, user)
    emailed = send_work_order_email(
        to_email=pv.vendor.email,
        vendor_name=pv.vendor.business_name,
        work_order_number=pv.work_order_number,
        project_label=f"{project.code} {project.title}",
        agreed_cost=format_inr(pv.agreed_cost),
        report_due=project.expected_report_date.strftime("%d %b %Y") if project.expected_report_date else "-",
        pdf=pdf,
        filename=work_order_filename(pv),
    )
    if emailed:
        pv.work_order_sent_at = utcnow()
        pv.work_order_outdated = False
    action = "Emailed work order" if emailed else "Work order email not sent (email not set up)"
    log_action(db, user, action, "Project", project.id, f"{pv.work_order_number} to {pv.vendor.email}")
    db.commit()
    return WorkOrderSent(work_order_number=pv.work_order_number, to_email=pv.vendor.email, emailed=emailed)


# ---------- Client MOU ----------

@router.get("/{project_id}/mou.pdf")
def download_client_mou(
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDIT_ROLES)),
):
    """The client's MOU for this project, filled in from the client and the project."""
    project = _load(db, project_id)
    pdf = render_client_mou_pdf(project)
    log_action(db, user, "Downloaded client MOU", "Project", project.id, project.code)
    db.commit()
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{mou_filename(project)}"'},
    )


@router.post("/{project_id}/mou/send", response_model=MouSent)
def send_client_mou(
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDIT_ROLES)),
):
    """Email the MOU to the client, copying its CC addresses. Also sent once when the project is created."""
    return _email_mou(db, _load(db, project_id), user)
