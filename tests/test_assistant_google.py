"""Ask O2's Google tools (Gmail, Sheets, Drive). A fake Google stands in for the real one."""

import base64
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.assistant import google_auth, google_tools, runner
from app.assistant.google_auth import GoogleError
from app.assistant.llm import LLMReply
from app.assistant.secrets import seal, unseal
from app.models import AssistantAction, AssistantConversation, AssistantGoogleAccount
from tests.conftest import auth_header

REFRESH = "refresh-secret-1"
ACCESS = "access-token-1"
ALL_SCOPES = " ".join(google_auth.SCOPES)


class FakeModel:
    def __init__(self, *replies):
        self.replies, self.seen, self.tools = list(replies), [], []

    def __call__(self, messages, tools):
        self.seen.append(messages)
        self.tools.append(tools)
        return self.replies.pop(0)


def call(name, args, call_id="g1"):
    return LLMReply(text="", tool_calls=[{"id": call_id, "name": name, "arguments": json.dumps(args)}])


class FakeGoogle:
    """Answers the Google endpoints Ask O2 uses and records every request."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.scope = ALL_SCOPES
        self.give_refresh = True
        self.refresh_revoked = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url, method = str(request.url), request.method
        if url.startswith(google_auth.TOKEN_URL):
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["refresh_token"]:
                if self.refresh_revoked:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                return httpx.Response(200, json={"access_token": "access-token-2", "expires_in": 3600})
            body = {"access_token": ACCESS, "expires_in": 3600, "scope": self.scope}
            if self.give_refresh:
                body["refresh_token"] = REFRESH
            return httpx.Response(200, json=body)
        if url.startswith(google_auth.USERINFO_URL):
            return httpx.Response(200, json={"email": "ceo@optiminastic.com"})
        if url.startswith(google_auth.REVOKE_URL):
            return httpx.Response(200)
        if "/messages/send" in url:
            return httpx.Response(200, json={"id": "sent-1"})
        if url.endswith("/trash") and "gmail" in url:
            return httpx.Response(200, json={})
        if "gmail" in url and "/messages/" in url:
            return httpx.Response(200, json={
                "id": "m1", "threadId": "t1", "snippet": "Invoice attached",
                "payload": {"headers": [{"name": "From", "value": "ravi@vendor.in"}, {"name": "Subject", "value": "Invoice"},
                                        {"name": "Message-ID", "value": "<abc@mail>"}],
                            "mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(b"Please pay").decode()}},
            })
        if "gmail" in url and url.split("?")[0].endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "m1"}], "resultSizeEstimate": 1})
        if "sheets" in url and method == "GET" and "/values/" not in url:
            return httpx.Response(200, json={"properties": {"title": "Payouts"}, "sheets": [{"properties": {"title": "Sheet1", "sheetId": 7}}]})
        if "sheets" in url and ":batchUpdate" in url:
            return httpx.Response(200, json={})
        if "sheets" in url and ":append" in url:
            return httpx.Response(200, json={"updates": {"updatedRows": 1, "updatedRange": "Sheet1!A5:B5"}})
        if "drive" in url and method == "GET":
            return httpx.Response(200, json={"files": [{"id": "f1", "name": "GST 2026"}]})
        if "drive" in url and method == "PATCH":
            return httpx.Response(200, json={"id": "f1", "name": "old.csv"})
        return httpx.Response(404, json={"error": {"message": f"unexpected {method} {url}"}})

    def last(self, fragment: str) -> httpx.Request:
        return [r for r in self.requests if fragment in str(r.url)][-1]


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(google_auth, "_transport", httpx.MockTransport(fake))
    monkeypatch.setattr(google_auth.settings, "google_client_id", "client-id")
    monkeypatch.setattr(google_auth.settings, "google_client_secret", "client-secret")
    return fake


@pytest.fixture
def account(db, users, google):
    row = AssistantGoogleAccount(
        user_id=users["ceo"].id, email="ceo@optiminastic.com", scopes=ALL_SCOPES,
        tokens=seal({"refresh_token": REFRESH, "access_token": ACCESS,
                     "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}),
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def conv(db, users):
    row = AssistantConversation(user_id=users["ceo"].id, title="New chat")
    db.add(row)
    db.commit()
    return row


# ---------- sign-in ----------


def test_the_sign_in_link_asks_for_offline_access_and_every_scope(users, google):
    query = parse_qs(urlsplit(google_auth.authorize_url(users["ceo"])).query)
    assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
    assert set(query["scope"][0].split()) == set(google_auth.SCOPES)
    assert query["redirect_uri"] == ["http://testserver/portal/assistant/google"]
    google_auth.check_state(query["state"][0], users["ceo"])


def test_a_state_from_another_user_or_tampered_is_refused(users, google):
    state = google_auth.make_state(users["ceo"])
    with pytest.raises(GoogleError, match="someone else"):
        google_auth.check_state(state, users["cfo"])
    with pytest.raises(GoogleError, match="expired"):
        google_auth.check_state(state + "x", users["ceo"])


def test_connecting_stores_the_tokens_encrypted(db, users, google):
    state = google_auth.make_state(users["ceo"])
    account = google_auth.connect(db, users["ceo"], "code-1", state)
    db.commit()
    assert account.email == "ceo@optiminastic.com"
    assert REFRESH not in account.tokens and unseal(account.tokens)["refresh_token"] == REFRESH
    form = parse_qs(google.last(google_auth.TOKEN_URL).content.decode())
    assert form["code"] == ["code-1"] and form["client_secret"] == ["client-secret"]


def test_every_box_must_be_ticked(db, users, google):
    google.scope = "openid email " + google_auth.GMAIL_SCOPE
    with pytest.raises(GoogleError, match="Tick every box"):
        google_auth.connect(db, users["ceo"], "code-1", google_auth.make_state(users["ceo"]))


def test_no_refresh_token_is_a_clear_error(db, users, google):
    google.give_refresh = False
    with pytest.raises(GoogleError, match="offline access"):
        google_auth.connect(db, users["ceo"], "code-1", google_auth.make_state(users["ceo"]))


def test_an_expired_access_token_is_refreshed(db, account, google):
    stored = unseal(account.tokens)
    account.tokens = seal({**stored, "expires_at": "2000-01-01T00:00:00+00:00"})
    assert google_auth.access_token(db, account) == "access-token-2"
    assert unseal(account.tokens)["access_token"] == "access-token-2"


def test_revoked_access_asks_to_reconnect(db, account, google):
    google.refresh_revoked = True
    with pytest.raises(GoogleError, match="Connect Google again"):
        google_auth.access_token(db, account, force_refresh=True)


# ---------- the agent ----------


def test_google_tools_appear_only_once_connected(db, users, google):
    assert google_tools.tool_schemas(db, users["ceo"]) == []


def test_google_tools_for_a_connected_user(db, users, account):
    names = {t["function"]["name"] for t in google_tools.tool_schemas(db, users["ceo"])}
    assert {"google__gmail_send", "google__sheets_append", "google__drive_trash"} <= names
    assert google_tools.tool_schemas(db, users["cfo"]) == []  # the CFO has not connected their own


def test_searching_gmail_runs_at_once(db, users, conv, account, google, monkeypatch):
    fake = FakeModel(call("google__gmail_search", {"query": "from:ravi"}), LLMReply(text="One email."))
    monkeypatch.setattr(runner.llm, "chat", fake)
    runner.handle_message(db, users["ceo"], conv, "Any mail from Ravi?", [])
    assert db.query(AssistantAction).count() == 0
    reply = json.loads(fake.seen[1][-1]["content"])
    assert reply["messages"][0]["subject"] == "Invoice"
    assert google.last("/messages?").url.params["q"] == "from:ravi"


def test_sending_mail_waits_for_confirm_and_runs_once(db, users, conv, account, google, monkeypatch):
    args = {"to": "ravi@vendor.in", "subject": "Paid\nBcc: evil@x.com", "body": "Your bill is paid.", "reply_to_message_id": "m1"}
    monkeypatch.setattr(runner.llm, "chat", FakeModel(call("google__gmail_send", args), LLMReply(text="Sent.")))
    runner.handle_message(db, users["ceo"], conv, "Tell Ravi it is paid", [])
    action = db.query(AssistantAction).one()
    assert action.status == "pending" and action.summary == "Send an email"
    assert {"label": "Google account", "value": "ceo@optiminastic.com"} in action.fields
    assert not [r for r in google.requests if "/messages/send" in str(r.url)]

    runner.confirm_action(db, users["ceo"], action.id)
    db.refresh(action)
    assert action.status == "done"
    sent = json.loads(google.last("/messages/send").content)
    raw = base64.urlsafe_b64decode(sent["raw"]).decode()
    assert "To: ravi@vendor.in" in raw and "In-Reply-To: <abc@mail>" in raw and sent["threadId"] == "t1"
    assert "\nBcc:" not in raw  # a line break in the subject cannot add a header
    with pytest.raises(Exception):
        runner.confirm_action(db, users["ceo"], action.id)


def test_deleting_sheet_rows_finds_the_tab(db, users, account, google):
    result = google_tools.run(db, users["ceo"], google_tools.find("google__sheets_delete_rows"),
                              {"spreadsheet": "https://docs.google.com/spreadsheets/d/abc123/edit", "tab": "Sheet1", "first_row": 3, "last_row": 4})
    assert result.ok and result.data == {"deleted_rows": 2, "tab": "Sheet1"}
    request = json.loads(google.last(":batchUpdate").content)["requests"][0]["deleteDimension"]["range"]
    assert request == {"sheetId": 7, "dimension": "ROWS", "startIndex": 2, "endIndex": 4}
    assert "/spreadsheets/abc123:batchUpdate" in str(google.last(":batchUpdate").url)


def test_a_missing_tab_is_a_clear_error(db, users, account, google):
    result = google_tools.run(db, users["ceo"], google_tools.find("google__sheets_delete_rows"),
                              {"spreadsheet": "abc123", "tab": "Nope", "first_row": 1})
    assert not result.ok and 'No tab named "Nope"' in result.error


def test_drive_search_quotes_the_name(db, users, account, google):
    google_tools.run(db, users["ceo"], google_tools.find("google__drive_search"), {"query": "O'Brien's GST", "kind": "pdf"})
    q = google.last("drive/v3/files").url.params["q"]
    assert q == "trashed = false and name contains 'O\\'Brien\\'s GST' and mimeType = 'application/pdf'"


def test_drive_delete_only_moves_to_trash(db, users, account, google):
    result = google_tools.run(db, users["ceo"], google_tools.find("google__drive_trash"), {"file_id": "https://drive.google.com/file/d/f1/view"})
    assert result.ok and json.loads(google.last("drive/v3/files/f1").content) == {"trashed": True}
    assert not [r for r in google.requests if r.method == "DELETE"]


def test_a_change_after_disconnecting_fails_safely(db, users, conv, account, google, monkeypatch):
    monkeypatch.setattr(runner.llm, "chat", FakeModel(call("google__drive_trash", {"file_id": "f1"}), LLMReply(text="Not connected.")))
    runner.handle_message(db, users["ceo"], conv, "Delete f1", [])
    action = db.query(AssistantAction).one()
    google_auth.disconnect(db, account)
    db.commit()
    runner.confirm_action(db, users["ceo"], action.id)
    db.refresh(action)
    assert action.status == "failed" and "not connected" in action.error
    assert not [r for r in google.requests if r.method == "PATCH"]


# ---------- API ----------


def test_status_never_returns_tokens(client, users, account):
    res = client.get("/api/assistant/google", headers=auth_header(users["ceo"]))
    assert res.status_code == 200
    assert res.json()["connected"] is True and res.json()["email"] == "ceo@optiminastic.com"
    assert REFRESH not in res.text and ACCESS not in res.text
    assert client.get("/api/assistant/google", headers=auth_header(users["cfo"])).json()["connected"] is False


def test_connect_and_disconnect_over_the_api(client, users, google, db):
    start = client.post("/api/assistant/google/start", headers=auth_header(users["cfo"]))
    state = parse_qs(urlsplit(start.json()["url"]).query)["state"][0]
    res = client.post("/api/assistant/google/connect", json={"code": "c", "state": state}, headers=auth_header(users["cfo"]))
    assert res.status_code == 200 and res.json()["connected"] is True
    assert client.delete("/api/assistant/google", headers=auth_header(users["cfo"])).status_code == 204
    assert db.query(AssistantGoogleAccount).count() == 0
    assert google.last(google_auth.REVOKE_URL)


def test_someone_elses_state_is_refused_over_the_api(client, users, google):
    state = google_auth.make_state(users["ceo"])
    res = client.post("/api/assistant/google/connect", json={"code": "c", "state": state}, headers=auth_header(users["cfo"]))
    assert res.status_code == 422


def test_not_set_up_and_other_roles(client, users, monkeypatch):
    monkeypatch.setattr(google_auth.settings, "google_client_id", "")
    assert client.post("/api/assistant/google/start", headers=auth_header(users["ceo"])).status_code == 503
    assert client.get("/api/assistant/google", headers=auth_header(users["ceo"])).json()["configured"] is False
    for role in ("exec", "manager", "coordinator"):
        assert client.get("/api/assistant/google", headers=auth_header(users[role])).status_code == 403
