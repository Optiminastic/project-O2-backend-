"""Google sign-in for Ask O2: each CEO or CFO connects their own Google account.

Standard OAuth web flow. O2 sends the user to Google with a signed ``state``; Google sends them back to
the frontend page at ``redirect_uri()``, which posts the code here. The refresh token is stored
encrypted (app.assistant.secrets) and access tokens are refreshed as they expire.
"""

import secrets as token_bytes
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from app.assistant.secrets import SecretUnreadable, seal, unseal
from app.config import settings
from app.models import AssistantGoogleAccount, User

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
SCOPES = ("openid", "email", GMAIL_SCOPE, SHEETS_SCOPE, DRIVE_SCOPE)
REQUIRED_SCOPES = (GMAIL_SCOPE, SHEETS_SCOPE, DRIVE_SCOPE)

STATE_PURPOSE = "google-connect"
STATE_TTL = timedelta(minutes=10)
REFRESH_MARGIN = timedelta(seconds=60)
TIMEOUT_SECONDS = 20
ERROR_TEXT_MAX = 300

# Tests swap in httpx.MockTransport.
_transport: httpx.BaseTransport | None = None


class GoogleError(Exception):
    """Something the user can act on: shown as the tool's or the page's error."""


def is_configured() -> bool:
    return bool(settings.google_client_id and settings.google_client_secret)


def redirect_uri() -> str:
    """Where Google sends the user back. It must be listed exactly in the Google Cloud OAuth client."""
    return settings.google_redirect_uri or f"{settings.frontend_origin.rstrip('/')}/portal/assistant/google"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _state_key() -> str:
    # A key of its own, so a state can never pass as a login token or the other way round.
    return f"{settings.secret_key}:{STATE_PURPOSE}"


def make_state(user: User) -> str:
    payload = {"sub": str(user.id), "purpose": STATE_PURPOSE, "nonce": token_bytes.token_urlsafe(12), "exp": _now() + STATE_TTL}
    return jwt.encode(payload, _state_key(), algorithm=settings.algorithm)


def check_state(state: str, user: User) -> None:
    try:
        payload = jwt.decode(state, _state_key(), algorithms=[settings.algorithm])
    except JWTError as exc:
        raise GoogleError("The Google sign-in link expired. Click Connect Google again.") from exc
    if payload.get("purpose") != STATE_PURPOSE or payload.get("sub") != str(user.id):
        raise GoogleError("This Google sign-in was started by someone else. Click Connect Google again.")


def authorize_url(user: User) -> str:
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",  # a refresh token, so the agent keeps working after an hour
        "prompt": "consent",  # always return a refresh token, even on a second connect
        "include_granted_scopes": "true",
        "hd": settings.workspace_email_domain,  # suggest the company account in Google's picker
        "state": make_state(user),
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def http() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT_SECONDS, transport=_transport, follow_redirects=False)


def error_message(res: httpx.Response, fallback: str) -> str:
    """Google's own error text, when it gives one."""
    try:
        body = res.json()
    except ValueError:
        return fallback
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or fallback)[:ERROR_TEXT_MAX]
    if isinstance(error, str):
        return str(body.get("error_description") or error)[:ERROR_TEXT_MAX]
    return fallback


def _token_request(data: dict) -> dict:
    payload = {"client_id": settings.google_client_id, "client_secret": settings.google_client_secret, **data}
    try:
        with http() as client:
            res = client.post(TOKEN_URL, data=payload)
    except httpx.HTTPError as exc:
        raise GoogleError("Google could not be reached. Try again.") from exc
    if res.status_code == 400 and "invalid_grant" in res.text:
        raise GoogleError("Google access was removed or expired. Connect Google again in Plugins.")
    if res.status_code >= 400:
        raise GoogleError(error_message(res, "Google refused the sign-in."))
    return res.json()


def _expiry(tokens: dict) -> str:
    return (_now() + timedelta(seconds=int(tokens.get("expires_in", 3600)))).isoformat()


def connect(db: Session, user: User, code: str, state: str) -> AssistantGoogleAccount:
    """Swap Google's code for tokens and save the account, replacing any earlier one for this user."""
    if not is_configured():
        raise GoogleError("Google is not set up on the server yet.")
    check_state(state, user)
    tokens = _token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri()})
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        raise GoogleError("Google did not allow offline access. Click Connect Google again.")
    granted = set(str(tokens.get("scope", "")).split())
    if not all(scope in granted for scope in REQUIRED_SCOPES):
        raise GoogleError("Tick every box on Google's screen (Gmail, Sheets and Drive), then connect again.")
    try:
        with http() as client:
            info = client.get(USERINFO_URL, headers={"Authorization": f"Bearer {tokens['access_token']}"})
    except httpx.HTTPError as exc:
        raise GoogleError("Google could not be reached. Try again.") from exc
    email = info.json().get("email") if info.status_code == 200 else None
    if not email:
        raise GoogleError("Google did not share the account's email address.")

    account = db.query(AssistantGoogleAccount).filter_by(user_id=user.id).first() or AssistantGoogleAccount(user_id=user.id)
    account.email = email
    account.scopes = " ".join(sorted(granted))
    account.tokens = seal({"refresh_token": refresh_token, "access_token": tokens["access_token"], "expires_at": _expiry(tokens)})
    db.add(account)
    db.flush()
    return account


def account_for(db: Session, user: User) -> AssistantGoogleAccount | None:
    return db.query(AssistantGoogleAccount).filter_by(user_id=user.id).first()


def disconnect(db: Session, account: AssistantGoogleAccount) -> None:
    """Revoke O2's access at Google (best effort) and forget the account."""
    try:
        token = unseal(account.tokens).get("refresh_token")
        if token:
            with http() as client:
                client.post(REVOKE_URL, data={"token": token})
    except (SecretUnreadable, httpx.HTTPError):
        pass  # forgetting the account below still cuts O2 off
    db.delete(account)
    db.flush()


def access_token(db: Session, account: AssistantGoogleAccount, force_refresh: bool = False) -> str:
    """A live access token, refreshed when it is about to expire."""
    try:
        stored = unseal(account.tokens)
    except SecretUnreadable as exc:
        raise GoogleError("The saved Google sign-in can no longer be read. Connect Google again in Plugins.") from exc
    expires_at = datetime.fromisoformat(stored.get("expires_at", "1970-01-01T00:00:00+00:00"))
    if not force_refresh and stored.get("access_token") and expires_at > _now() + REFRESH_MARGIN:
        return stored["access_token"]
    tokens = _token_request({"grant_type": "refresh_token", "refresh_token": stored["refresh_token"]})
    stored.update(access_token=tokens["access_token"], expires_at=_expiry(tokens))
    account.tokens = seal(stored)
    db.flush()
    return stored["access_token"]


def call(db: Session, account: AssistantGoogleAccount, method: str, url: str, **kwargs) -> dict:
    """One Google API call as the account. A 401 refreshes the token and tries once more."""
    for attempt in range(2):
        headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {access_token(db, account, force_refresh=attempt == 1)}"}
        try:
            with http() as client:
                res = client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise GoogleError("Google could not be reached. Try again.") from exc
        if res.status_code == 401 and attempt == 0:
            kwargs["headers"] = {k: v for k, v in headers.items() if k != "Authorization"}
            continue
        if res.status_code >= 400:
            raise GoogleError(error_message(res, f"Google answered {res.status_code}."))
        return res.json() if res.content else {}
    raise GoogleError("Google refused the saved sign-in. Connect Google again in Plugins.")
