import os
from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.database import get_db
from app.core.deps import get_current_user, require_roles
from app.models import Client, User, UserRole
from app.schemas.client import MSME_NUMBER_REQUIRED, ClientCreate, ClientUpdate, ClientOut, clean_other_emails
from app.routers.vendors import DOCUMENT_TYPES, MAX_DOCUMENT_BYTES
from app.services import storage
from app.services.audit import log_action
from app.services.agents import resolve_agent_id

router = APIRouter(prefix="/clients", tags=["clients"])

# On the intake form and so never cleared by an edit.
REQUIRED_FIELDS = ("business_name", "email", "billing_address", "gst_number")

# Who may edit a client (and so attach or remove its documents).
EDITOR_ROLES = (UserRole.ADMIN_CEO, UserRole.CFO, UserRole.FINANCE_MANAGER)

# The files a client can carry, one of each, stored as <kind>_path and <kind>_name.
DocumentKind = Literal["mou", "proposal"]
DOCUMENT_LABELS: dict[str, str] = {"mou": "MOU", "proposal": "proposal"}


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
    data["other_emails"] = ",".join(payload.other_emails) or None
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
    if "other_emails" in changes:
        cleaned = clean_other_emails(changes["other_emails"], changes.get("email") or client.email)
        changes["other_emails"] = ",".join(cleaned) or None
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


# ---------- The client's MOU and proposal ----------

def _client(db: Session, client_id: int) -> Client:
    client = db.get(Client, client_id)
    if not client:
        raise HTTPException(404, "Client not found")
    return client


@router.post("/{client_id}/documents/{kind}", response_model=ClientOut)
async def upload_client_document(
    client_id: int,
    kind: DocumentKind,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDITOR_ROLES)),
):
    """Attach (or replace) the client's MOU or proposal: a PDF or an image."""
    client = _client(db, client_id)
    label = DOCUMENT_LABELS[kind]
    if file.content_type not in DOCUMENT_TYPES:
        raise HTTPException(400, f"Upload the {label} as a PDF or an image (PNG, JPG or WebP).")
    content = await file.read(MAX_DOCUMENT_BYTES + 1)
    if len(content) > MAX_DOCUMENT_BYTES:
        raise HTTPException(400, "The file is larger than 10 MB.")
    if not content:
        raise HTTPException(400, "The file is empty.")
    name = os.path.basename(file.filename or kind)[:200]
    setattr(client, f"{kind}_path", storage.save(content, name, file.content_type))
    setattr(client, f"{kind}_name", name)
    log_action(db, user, f"Uploaded client {label}", "Client", client.id, name)
    db.commit()
    db.refresh(client)
    return client


@router.get("/{client_id}/documents/{kind}")
def download_client_document(
    client_id: int,
    kind: DocumentKind,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    client = _client(db, client_id)
    path, name = getattr(client, f"{kind}_path"), getattr(client, f"{kind}_name")
    if not path:
        raise HTTPException(404, f"No {DOCUMENT_LABELS[kind]} uploaded for this client")
    url = storage.resolve_url(path)
    if url:
        return RedirectResponse(url)
    if not os.path.exists(path):
        raise HTTPException(404, "The document file is missing")
    return FileResponse(path, filename=name or kind)


@router.delete("/{client_id}/documents/{kind}", status_code=204)
def remove_client_document(
    client_id: int,
    kind: DocumentKind,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*EDITOR_ROLES)),
):
    client = _client(db, client_id)
    label = DOCUMENT_LABELS[kind]
    name = getattr(client, f"{kind}_name")
    if not getattr(client, f"{kind}_path"):
        raise HTTPException(404, f"No {label} uploaded for this client")
    setattr(client, f"{kind}_path", None)
    setattr(client, f"{kind}_name", None)
    log_action(db, user, f"Removed client {label}", "Client", client.id, name)
    db.commit()
