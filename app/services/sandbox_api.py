"""Sandbox (https://sandbox.co.in), the Indian tax and KYC API behind the vendor PAN and GST checks.

Every call needs an access token from POST /authenticate (headers x-api-key and x-api-secret).
The token lasts 24 hours and is sent raw, without "Bearer", in the authorization header
together with x-api-key. It is cached here and fetched again shortly before it expires, or
once when Sandbox refuses it.

The key, secret and token are never logged.
"""

import threading
import time

import httpx

from app.config import settings

TIMEOUT_SECONDS = 15.0
# Reading a document (OCR) takes longer than a lookup.
UPLOAD_TIMEOUT_SECONDS = 60.0
# Sandbox's tokens last 24 hours; fetch a new one an hour early.
TOKEN_LIFETIME_SECONDS = 23 * 60 * 60
# Sandbox answers 401 or 403 for an expired or revoked token.
AUTH_REFUSED = (401, 403)

# Tests swap in a mock transport here.
_transport: httpx.BaseTransport | None = None

_lock = threading.Lock()
_token: str | None = None
_token_expires_at = 0.0


class SandboxError(Exception):
    """Sandbox could not be reached or refused the request. The message is safe to log."""


def is_configured() -> bool:
    return bool(settings.sandbox_api_key and settings.sandbox_api_secret)


def _authenticate() -> str:
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS, transport=_transport) as http:
            resp = http.post(
                f"{settings.sandbox_api_url.rstrip('/')}/authenticate",
                headers={"x-api-key": settings.sandbox_api_key, "x-api-secret": settings.sandbox_api_secret},
            )
        body = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise SandboxError(f"Sandbox sign-in failed: {type(exc).__name__}") from exc
    token = (body.get("data") or {}).get("access_token") if isinstance(body, dict) else None
    if resp.status_code != 200 or not token:
        raise SandboxError(f"Sandbox sign-in refused (HTTP {resp.status_code})")
    return token


def _access_token(renew: bool = False) -> str:
    global _token, _token_expires_at
    with _lock:
        if renew or not _token or time.monotonic() >= _token_expires_at:
            _token = _authenticate()
            _token_expires_at = time.monotonic() + TOKEN_LIFETIME_SECONDS
        return _token


def forget_token() -> None:
    """Drop the cached token (tests, or after the key changes)."""
    global _token, _token_expires_at
    with _lock:
        _token, _token_expires_at = None, 0.0


def _post(path: str, token: str, timeout: float, **content) -> httpx.Response:
    """One POST; ``content`` is httpx's json= and params=, or files= for an upload."""
    with httpx.Client(timeout=timeout, transport=_transport) as http:
        return http.post(
            f"{settings.sandbox_api_url.rstrip('/')}{path}",
            headers={"authorization": token, "x-api-key": settings.sandbox_api_key, "x-api-version": "1.0"},
            **content,
        )


def _send(path: str, timeout: float, **content) -> tuple[int, dict]:
    try:
        resp = _post(path, _access_token(), timeout, **content)
        if resp.status_code in AUTH_REFUSED:
            resp = _post(path, _access_token(renew=True), timeout, **content)
        body = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise SandboxError(f"Sandbox request to {path} failed: {type(exc).__name__}") from exc
    return resp.status_code, body if isinstance(body, dict) else {}


def post(
    path: str, payload: dict, params: dict | None = None, timeout: float = TIMEOUT_SECONDS
) -> tuple[int, dict]:
    """POST JSON to Sandbox with a valid token; the status code and the JSON body.

    ``timeout`` bounds the request itself (a shorter one suits a check made while the user waits).
    """
    return _send(path, timeout, json=payload, params=params)


def post_file(
    path: str, filename: str, content: bytes, content_type: str, timeout: float = UPLOAD_TIMEOUT_SECONDS
) -> tuple[int, dict]:
    """POST a file to Sandbox as multipart form data (field ``file``); the status code and the JSON body."""
    return _send(path, timeout, files={"file": (filename, content, content_type)})
