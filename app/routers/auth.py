import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

from app.config import settings
from app.core import rate_limit
from app.database import get_db
from app.core.security import verify_password, create_access_token, hash_password
from app.core.deps import get_current_user
from app.core.workspace import normalize_workspace_email
from app.models import User, UserRole, Invitation, InvitationStatus, PasswordReset
from app.schemas.auth import (
    Token,
    UserOut,
    SignupRequest,
    SignupStatusOut,
    InvitePreviewOut,
    AcceptInviteRequest,
    ForgotPasswordRequest,
    ResetPasswordRequest,
    ResetPreviewOut,
)
from app.services.email import send_password_reset_email

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=Token)
def login(request: Request, form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    """OAuth2 password login. `username` is the user's email.

    After too many wrong passwords for an email or from one IP, logins are refused
    with 429 for a while, even with the right password.
    """
    email = form.username.strip().lower()
    rate_limit.check_login_allowed(request, email)
    user = db.query(User).filter(User.email == email).first()
    if not user or not verify_password(form.password, user.hashed_password):
        rate_limit.record_login_failure(request, email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    rate_limit.record_login_success(email)
    user.last_login_at = datetime.now(timezone.utc)
    db.commit()
    token = create_access_token(subject=user.email, role=user.role.value, name=user.name)
    return Token(access_token=token)


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user


# ---------- Signup: the very first account becomes the CEO ----------
@router.get("/signup-available", response_model=SignupStatusOut)
def signup_available(db: Session = Depends(get_db)):
    """Direct signup is open only until the first account exists."""
    return SignupStatusOut(available=db.query(User).count() == 0)


@router.post("/signup", response_model=Token)
def signup(payload: SignupRequest, db: Session = Depends(get_db)):
    if db.query(User).count() > 0:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Signup is closed. Ask your administrator for an invite.",
        )
    email = normalize_workspace_email(payload.email)
    user = User(
        name=payload.name.strip(),
        email=email,
        hashed_password=hash_password(payload.password),
        role=UserRole.ADMIN_CEO,
        last_login_at=datetime.now(timezone.utc),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token(subject=user.email, role=user.role.value, name=user.name)
    return Token(access_token=token)


# ---------- Invitations: public token lookup + accept ----------
def _invite_or_404(token: str, db: Session) -> Invitation:
    inv = db.query(Invitation).filter(Invitation.token == token).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Invitation not found")
    return inv


def _invite_expired(inv: Invitation) -> bool:
    exp = inv.expires_at
    if exp.tzinfo is None:  # tolerate naive datetimes (e.g. SQLite)
        exp = exp.replace(tzinfo=timezone.utc)
    return exp < datetime.now(timezone.utc)


@router.get("/invite/{token}", response_model=InvitePreviewOut)
def invite_preview(token: str, db: Session = Depends(get_db)):
    inv = _invite_or_404(token, db)
    valid = inv.status == InvitationStatus.PENDING and not _invite_expired(inv)
    return InvitePreviewOut(name=inv.name, email=inv.email, role=inv.role, valid=valid)


@router.post("/invite/{token}/accept", response_model=Token)
def accept_invite(token: str, payload: AcceptInviteRequest, db: Session = Depends(get_db)):
    inv = _invite_or_404(token, db)
    if inv.status != InvitationStatus.PENDING:
        raise HTTPException(status_code=400, detail="This invitation has already been used or revoked.")
    if _invite_expired(inv):
        raise HTTPException(status_code=400, detail="This invitation has expired. Ask for a new one.")
    existing = db.query(User).filter(User.email == inv.email).first()
    if existing is not None and existing.is_active:
        raise HTTPException(status_code=400, detail="An account with this email already exists.")

    name = payload.name.strip() if payload.name and payload.name.strip() else inv.name
    if existing is not None:
        # A deactivated member invited again: their account comes back with the new role and password.
        user = existing
        user.name, user.role, user.is_active = name, inv.role, True
        user.hashed_password = hash_password(payload.password)
        user.last_login_at = datetime.now(timezone.utc)
    else:
        user = User(
            name=name,
            email=inv.email,
            hashed_password=hash_password(payload.password),
            role=inv.role,
            last_login_at=datetime.now(timezone.utc),
        )
        db.add(user)
    inv.status = InvitationStatus.ACCEPTED
    inv.accepted_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(user)

    token_str = create_access_token(subject=user.email, role=user.role.value, name=user.name)
    return Token(access_token=token_str)


# ---------- Forgot password ----------

# One email per account per minute, however often the form is sent.
RESET_EMAIL_GAP = timedelta(minutes=1)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _reset_url(token: str) -> str:
    return f"{settings.frontend_origin.split(',')[0].strip().rstrip('/')}/portal/reset-password?token={token}"


def _live_reset(token: str, db: Session) -> PasswordReset | None:
    """The reset for ``token`` if it is unused, unexpired and its user is still active."""
    row = db.query(PasswordReset).filter(PasswordReset.token_hash == _hash_token(token)).first()
    if row is None or row.used_at is not None:
        return None
    expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
    if expires < datetime.now(timezone.utc):
        return None
    user = db.get(User, row.user_id)
    return row if user is not None and user.is_active else None


@router.post("/forgot-password", status_code=202)
def forgot_password(payload: ForgotPasswordRequest, db: Session = Depends(get_db)):
    """Email a one-time link to set a new password. The answer is the same whether or not the
    email has an account, so the form cannot be used to find out who has one."""
    done = {"detail": "If that email has an account, a link to reset the password is on its way."}
    email = payload.email.strip().lower()
    user = db.query(User).filter(User.email == email, User.is_active.is_(True)).first()
    if user is None:
        return done
    now = datetime.now(timezone.utc)
    recent = (
        db.query(PasswordReset)
        .filter(PasswordReset.user_id == user.id, PasswordReset.created_at > now - RESET_EMAIL_GAP)
        .first()
    )
    if recent is not None:
        return done
    # A new link replaces any earlier one still unused.
    db.query(PasswordReset).filter(PasswordReset.user_id == user.id, PasswordReset.used_at.is_(None)).update(
        {PasswordReset.used_at: now}
    )
    token = secrets.token_urlsafe(32)
    db.add(PasswordReset(
        user_id=user.id,
        token_hash=_hash_token(token),
        expires_at=now + timedelta(minutes=settings.password_reset_expire_minutes),
    ))
    db.commit()
    send_password_reset_email(to_email=user.email, to_name=user.name, reset_url=_reset_url(token))
    return done


@router.get("/reset-password/{token}", response_model=ResetPreviewOut)
def reset_preview(token: str, db: Session = Depends(get_db)):
    row = _live_reset(token, db)
    return ResetPreviewOut(valid=row is not None, email=db.get(User, row.user_id).email if row else None)


@router.post("/reset-password/{token}", response_model=Token)
def reset_password(token: str, payload: ResetPasswordRequest, db: Session = Depends(get_db)):
    row = _live_reset(token, db)
    if row is None:
        raise HTTPException(status_code=400, detail="This reset link is invalid, has expired or was already used. Ask for a new one.")
    user = db.get(User, row.user_id)
    user.hashed_password = hash_password(payload.password)
    user.last_login_at = datetime.now(timezone.utc)
    row.used_at = datetime.now(timezone.utc)
    db.commit()
    rate_limit.record_login_success(user.email)  # clear any lockout from the forgotten password
    return Token(access_token=create_access_token(subject=user.email, role=user.role.value, name=user.name))
