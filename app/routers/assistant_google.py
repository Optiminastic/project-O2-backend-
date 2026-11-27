"""Connect Google for Ask O2: each CEO or CFO links their own account for Gmail, Sheets and Drive.

The tokens never leave the server; the page only learns whether Google is set up, whether this user
is connected, and with which email address.
"""

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.assistant import google_auth
from app.assistant.google_auth import GoogleError
from app.core.deps import require_roles
from app.database import get_db
from app.models import User, UserRole
from app.services.audit import log_action

router = APIRouter(prefix="/assistant/google", tags=["assistant"])
member = require_roles(UserRole.ADMIN_CEO, UserRole.CFO)

CODE_MAX = 2000
STATE_MAX = 2000


class ConnectIn(BaseModel):
    code: str = Field(min_length=1, max_length=CODE_MAX)
    state: str = Field(min_length=1, max_length=STATE_MAX)


def _status(db: Session, user: User) -> dict:
    account = google_auth.account_for(db, user)
    return {
        "configured": google_auth.is_configured(),
        "connected": account is not None,
        "email": account.email if account else None,
        "redirect_uri": google_auth.redirect_uri(),
    }


@router.get("")
def google_status(user: User = Depends(member), db: Session = Depends(get_db)):
    return _status(db, user)


@router.post("/start")
def start(user: User = Depends(member)):
    """The Google sign-in address to send the user to."""
    if not google_auth.is_configured():
        raise HTTPException(status_code=503, detail="Google is not set up on the server yet.")
    return {"url": google_auth.authorize_url(user)}


@router.post("/connect")
def connect(body: ConnectIn, user: User = Depends(member), db: Session = Depends(get_db)):
    try:
        account = google_auth.connect(db, user, body.code, body.state)
    except GoogleError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    log_action(db, user, "Connected Google to Ask O2", "assistant_google_account", account.id, account.email)
    db.commit()
    return _status(db, user)


@router.delete("", status_code=204)
def disconnect(user: User = Depends(member), db: Session = Depends(get_db)):
    account = google_auth.account_for(db, user)
    if account is not None:
        log_action(db, user, "Disconnected Google from Ask O2", "assistant_google_account", account.id, account.email)
        google_auth.disconnect(db, account)
        db.commit()
    return Response(status_code=204)
