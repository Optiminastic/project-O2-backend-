import os

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.core.deps import get_current_user, require_roles
from app.models import Client, Project, User, UserRole
from app.schemas.client import (
    MSME_NUMBER_REQUIRED, ClientCreate, ClientMouProject, ClientOut, ClientUpdate, MouReminderSent, clean_cc_emails,
)
from app.routers.vendors import DOCUMENT_TYPES, MAX_DOCUMENT_BYTES
from app.services import storage
from app.services.audit import log_action
from app.services.agents import resolve_agent_id
from app.services.client_mou import MouDelivery, client_recipients, send_signed_mou_reminder

router = APIRouter(prefix="/clients", tags=["clients"])

# On the intake form and so never cleared by an edit.
REQUIRED_FIELDS = ("business_name", "email", "billing_address", "gst_number")

# Who may edit a client (and so attach or remove its MOU).
EDITOR_ROLES = (UserRole.ADMIN_CEO, UserRole.CFO, UserRole.FINANCE_MANAGER)


@router.get("", response_model=list[ClientOut])
def list_clients(
    search: str | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    q = db.query(Client)
    if search:
        like = f"%{search}%"
        q = q.filter(or_(Client.business_name.ilike(like), Client.email.ilike(like)))
    return q.order_by(Client.created_at.desc()).all()


@router.post("", response_model=ClientOut, status_code=201)
def create_client(
    payload: ClientCreate,
    db: Session = Depends(get_db),
    user: User = Depends(
        require_roles(UserRole.ADMIN_CEO, UserRole.CFO, UserRole.FINANCE_MANAGER, UserRole.FINANCE_EXECUTIVE)
    ),
):
    data = payload.model_dump()
    data["cc_emails"] = ",".join(payload.cc_emails) or None
    data["agent_id"] = resolve_agent_id(db, data.get("agent_id"))
    client = Client(**data)
    db.add(client)
    db.flush()
    log_action(db, user, "Created client", "Client", client.id, client.business_name)
    db.commit()
    db.refresh(client)
    return client


@router.get("/{client_id}", response_model=ClientOut)
def get_client(client_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    client = db.get(Client, client_id)
    if not client:
        raise HTTPException(404, "Client not found")
    return client


@router.patch("/{client_id}", response_model=ClientOut)
def update_client(
    client_id: int,
    payload: ClientUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDITOR_ROLES)),
):
    client = db.get(Client, client_id)
    if not client:
        raise HTTPException(404, "Client not found")
    changes = payload.model_dump(exclude_unset=True)
    if "cc_emails" in changes:
        cleaned = clean_cc_emails(changes["cc_emails"], changes.get("email") or client.email)
        changes["cc_emails"] = ",".join(cleaned) or None
    if "agent_id" in changes:
        changes["agent_id"] = resolve_agent_id(db, changes["agent_id"])
    if "msme" in changes and changes["msme"] is None:
        changes.pop("msme")
    if changes.get("msme") is False:
        changes["msme_number"] = None  # the Udyam number belongs only to an MSME
    for k, v in changes.items():
        if v is None and k in REQUIRED_FIELDS:
            continue  # an edit cannot blank a required field
        setattr(client, k, v)
    if client.msme and not client.msme_number:
        db.rollback()
        raise HTTPException(422, MSME_NUMBER_REQUIRED)
    log_action(db, user, "Updated client", "Client", client.id)
    db.commit()
    db.refresh(client)
    return client


@router.delete("/{client_id}", status_code=204)
def delete_client(
    client_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.ADMIN_CEO, UserRole.CFO)),
):
    client = db.get(Client, client_id)
    if not client:
        raise HTTPException(404, "Client not found")
    db.delete(client)
    log_action(db, user, "Deleted client", "Client", client_id)
    db.commit()


# ---------- The client's signed MOU ----------

def _client(db: Session, client_id: int) -> Client:
    client = db.get(Client, client_id)
    if not client:
        raise HTTPException(404, "Client not found")
    return client


@router.post("/{client_id}/mou", response_model=ClientOut)
async def upload_client_mou(
    client_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDITOR_ROLES)),
):
    """Attach (or replace) the client's signed MOU: a PDF or an image."""
    client = _client(db, client_id)
    if file.content_type not in DOCUMENT_TYPES:
        raise HTTPException(400, "Upload the MOU as a PDF or an image (PNG, JPG or WebP).")
    content = await file.read(MAX_DOCUMENT_BYTES + 1)
    if len(content) > MAX_DOCUMENT_BYTES:
        raise HTTPException(400, "The file is larger than 10 MB.")
    if not content:
        raise HTTPException(400, "The file is empty.")
    name = os.path.basename(file.filename or "mou")[:200]
    client.mou_path = storage.save(content, name, file.content_type)
    client.mou_name = name
    log_action(db, user, "Uploaded client MOU", "Client", client.id, name)
    db.commit()
    db.refresh(client)
    return client


@router.get("/{client_id}/mou")
def download_client_mou(client_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    client = _client(db, client_id)
    if not client.mou_path:
        raise HTTPException(404, "No MOU uploaded for this client")
    url = storage.resolve_url(client.mou_path)
    if url:
        return RedirectResponse(url)
    if not os.path.exists(client.mou_path):
        raise HTTPException(404, "The MOU file is missing")
    return FileResponse(client.mou_path, filename=client.mou_name or "mou")


@router.delete("/{client_id}/mou", status_code=204)
def remove_client_mou(client_id: int, db: Session = Depends(get_db), user: User = Depends(require_roles(*EDITOR_ROLES))):
    client = _client(db, client_id)
    if not client.mou_path:
        raise HTTPException(404, "No MOU uploaded for this client")
    name = client.mou_name
    client.mou_path = None
    client.mou_name = None
    log_action(db, user, "Removed client MOU", "Client", client.id, name)
    db.commit()


# The audit entry for each outcome of a signed-MOU reminder.
REMINDER_AUDIT_ACTIONS = {
    MouDelivery.SENT: "Emailed signed MOU reminder",
    MouDelivery.NOT_SET_UP: "Signed MOU reminder not sent (email not set up)",
    MouDelivery.FAILED: "Signed MOU reminder failed to send",
}


@router.get("/{client_id}/mou/projects", response_model=list[ClientMouProject])
def list_client_mou_projects(client_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Every project of the client, newest first, with when its MOU was emailed."""
    _client(db, client_id)
    return db.query(Project).filter(Project.client_id == client_id).order_by(Project.created_at.desc()).all()


@router.post("/{client_id}/mou/remind", response_model=MouReminderSent)
def remind_signed_mou(client_id: int, db: Session = Depends(get_db), user: User = Depends(require_roles(*EDITOR_ROLES))):
    """Email the client one reminder to return the signed MOU of every project whose MOU was sent."""
    client = _client(db, client_id)
    projects = (
        db.query(Project)
        .options(selectinload(Project.client), selectinload(Project.services))
        .filter(Project.client_id == client_id, Project.mou_sent_at.is_not(None))
        .order_by(Project.created_at)
        .all()
    )
    if not projects:
        raise HTTPException(400, "No MOU has been sent for this client's projects yet.")
    delivery = send_signed_mou_reminder(client, projects)
    to_email, cc = client_recipients(client)
    codes = ", ".join(p.code for p in projects)
    log_action(db, user, REMINDER_AUDIT_ACTIONS[delivery], "Client", client.id, f"{codes} to {to_email}")
    db.commit()
    return MouReminderSent(to_email=to_email, cc=cc, emailed=delivery == MouDelivery.SENT,
                           failed=delivery == MouDelivery.FAILED, projects=len(projects))
