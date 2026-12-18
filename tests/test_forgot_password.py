from datetime import datetime, timedelta, timezone

import pytest

from app.models import PasswordReset
from app.routers import auth as auth_router


@pytest.fixture
def sent(monkeypatch):
    mails: list[dict] = []
    monkeypatch.setattr(auth_router, "send_password_reset_email", lambda **kw: mails.append(kw) or True)
    return mails


def _token(mail: dict) -> str:
    return mail["reset_url"].split("token=")[1]


def test_forgot_password_mails_a_one_time_link_that_sets_a_new_password(client, users, sent):
    res = client.post("/api/auth/forgot-password", json={"email": "EXEC@optiminastic.com"})
    assert res.status_code == 202
    assert len(sent) == 1 and sent[0]["to_email"] == "exec@optiminastic.com"
    token = _token(sent[0])
    assert "/portal/reset-password?token=" in sent[0]["reset_url"]
    assert client.get(f"/api/auth/reset-password/{token}").json() == {"valid": True, "email": "exec@optiminastic.com"}

    done = client.post(f"/api/auth/reset-password/{token}", json={"password": "brand-new-pass"})
    assert done.status_code == 200 and done.json()["access_token"]
    login = client.post("/api/auth/login", data={"username": "exec@optiminastic.com", "password": "brand-new-pass"})
    assert login.status_code == 200
    # Used once: the link no longer works.
    assert client.get(f"/api/auth/reset-password/{token}").json()["valid"] is False
    assert client.post(f"/api/auth/reset-password/{token}", json={"password": "another-pass"}).status_code == 400


def test_unknown_or_inactive_email_gets_the_same_answer_and_no_mail(client, users, db, sent):
    users["ceo"].is_active = False
    db.commit()
    for email in ("nobody@optiminastic.com", "ceo@optiminastic.com"):
        res = client.post("/api/auth/forgot-password", json={"email": email})
        assert res.status_code == 202
    assert sent == []


def test_expired_link_and_a_second_request_within_a_minute(client, users, db, sent):
    client.post("/api/auth/forgot-password", json={"email": "exec@optiminastic.com"})
    client.post("/api/auth/forgot-password", json={"email": "exec@optiminastic.com"})
    assert len(sent) == 1  # one email a minute
    row = db.query(PasswordReset).one()
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    assert client.post(f"/api/auth/reset-password/{_token(sent[0])}", json={"password": "brand-new-pass"}).status_code == 400


def test_short_password_is_refused(client, users, sent):
    client.post("/api/auth/forgot-password", json={"email": "exec@optiminastic.com"})
    assert client.post(f"/api/auth/reset-password/{_token(sent[0])}", json={"password": "short"}).status_code == 422
