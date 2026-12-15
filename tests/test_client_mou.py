"""Client MOU: generated from a project, emailed to the client when the project is created, downloaded or resent on request."""

import pytest

from app.config import settings
from app.models import AuditLog, Client, Project
from app.services import client_mou
from app.services.client_mou import legal_status, mou_annexure, mou_parties
from tests.conftest import auth_header
from tests.test_projects import create, project_body, vendors  # noqa: F401 - vendors is a fixture


@pytest.fixture
def project(client, users, client_row, vendors):  # noqa: F811
    res = create(client, users["manager"], project_body(client_row, vendors, contract_value=600000))
    assert res.status_code == 201, res.text
    return res.json()


def _load(db, project_id: int) -> Project:
    return db.get(Project, project_id)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("HOLISTIQUE BEAUTY PRODUCTS PRIVATE LIMITED", "Private Limited"),
        ("Acme Traders Pvt. Ltd.", "Private Limited"),
        ("Quanta Research LLP", "LLP"),
        ("Tata Steel Limited", "Limited"),
        ("Acme Traders", "-"),
    ],
)
def test_legal_status_comes_from_the_company_name(name, expected):
    assert legal_status(name) == expected


def test_parties_carry_the_client_and_our_signatory(db, project, client_row):
    client_row = db.get(Client, client_row.id)
    client_row.billing_address = "Worli, Mumbai"
    client_row.phone = "9820000000"
    db.commit()
    client_side, agency_side = mou_parties(_load(db, project["id"]))
    assert ("Company name", "Acme Traders") in client_side
    assert ("Address", "Worli, Mumbai") in client_side
    assert ("Contact number", "9820000000") in client_side
    assert ("GST number", "27BBBBB1111B1Z5") in client_side
    assert ("MSME certificate", "-") in client_side
    assert ("Represented by", "Signatory") in client_side
    assert ("Company name", settings.company_legal_name) in agency_side
    assert ("Represented by", settings.company_signatory_name) in agency_side


def test_annexure_lists_the_project_services_and_contract_value(db, project):
    rows = dict(mou_annexure(_load(db, project["id"])))
    assert rows["Project"] == "AXIS-Q4 - Axis Q4 market study"
    assert rows["Start month"] == "October 2026"
    assert rows["Contract value"] == "Rs. 6,00,000.00 plus applicable GST"
    assert "Data collection (SAC 998372)" in rows["Services"]


def test_mou_pdf_downloads(client, users, project):
    res = client.get(f"/api/projects/{project['id']}/mou.pdf", headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert res.content.startswith(b"%PDF")
    assert "MOU-AXIS-Q4" in res.headers["content-disposition"]


def test_executives_cannot_send_or_download_the_mou(client, users, project):
    h = auth_header(users["exec"])
    assert client.get(f"/api/projects/{project['id']}/mou.pdf", headers=h).status_code == 403
    assert client.post(f"/api/projects/{project['id']}/mou/send", headers=h).status_code == 403


def test_sending_without_email_set_up_records_nothing(client, users, project):
    h = auth_header(users["manager"])
    res = client.post(f"/api/projects/{project['id']}/mou/send", headers=h)
    assert res.status_code == 200, res.text
    assert res.json() == {"to_email": "accounts@acme.example", "cc": [], "emailed": False, "failed": False}
    assert client.get(f"/api/projects/{project['id']}", headers=h).json()["mou_sent_at"] is None


def test_sending_emails_the_client_with_cc_and_records_the_time(client, users, project, client_row, db, monkeypatch):
    row = db.get(Client, client_row.id)
    row.cc_emails = "cfo@acme.example,legal@acme.example"
    db.commit()
    sent = {}

    def fake_send(**kwargs):
        sent.update(kwargs)
        return True

    monkeypatch.setattr(client_mou, "send_email", fake_send)
    h = auth_header(users["manager"])
    res = client.post(f"/api/projects/{project['id']}/mou/send", headers=h)
    assert res.status_code == 200, res.text
    assert res.json()["emailed"] is True
    assert sent["to_email"] == "accounts@acme.example"
    assert sent["cc"] == ["cfo@acme.example", "legal@acme.example"]
    (filename, pdf, mime) = sent["attachments"][0]
    assert filename == "MOU-AXIS-Q4.pdf" and mime == "application/pdf" and pdf.startswith(b"%PDF")
    assert client.get(f"/api/projects/{project['id']}", headers=h).json()["mou_sent_at"] is not None


def test_a_project_without_a_client_has_no_mou(client, users, project, db):
    row = _load(db, project["id"])
    row.client_id = None
    db.commit()
    res = client.post(f"/api/projects/{project['id']}/mou/send", headers=auth_header(users["manager"]))
    assert res.status_code == 400
    assert "client" in res.json()["detail"].lower()


def _actions(db, project_id: int) -> list[str]:
    return [a.action for a in db.query(AuditLog).filter(AuditLog.entity_type == "Project", AuditLog.entity_id == project_id)]


def test_creating_a_project_emails_the_client_its_mou(client, users, client_row, vendors, db, monkeypatch):  # noqa: F811
    sent = {}

    def fake_send(**kwargs):
        sent.update(kwargs)
        return True

    monkeypatch.setattr(client_mou, "send_email", fake_send)
    res = create(client, users["manager"], project_body(client_row, vendors, contract_value=600000))
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["mou_sent_at"] is not None and body["mou_note"] is None
    assert sent["to_email"] == "accounts@acme.example"
    assert sent["attachments"][0][0] == "MOU-AXIS-Q4.pdf"
    assert "Emailed client MOU" in _actions(db, body["id"])


def test_creating_a_project_without_email_set_up_returns_a_note(client, users, client_row, vendors, db):  # noqa: F811
    res = create(client, users["manager"], project_body(client_row, vendors))
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["mou_sent_at"] is None and "email is not set up" in body["mou_note"]
    assert "Client MOU email not sent (email not set up)" in _actions(db, body["id"])


def test_a_failed_mou_email_does_not_fail_project_creation(client, users, client_row, vendors, db, monkeypatch):  # noqa: F811
    def broken_send(**kwargs):
        raise OSError("SMTP down")

    monkeypatch.setattr(client_mou, "send_email", broken_send)
    res = create(client, users["manager"], project_body(client_row, vendors))
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["mou_sent_at"] is None and "MOU was not sent" in body["mou_note"]
    assert db.get(Project, body["id"]) is not None
    assert "Client MOU not sent on project creation" in _actions(db, body["id"])


def _email_set_up(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_from_email", "noreply@example.com")


def test_a_failed_send_is_told_apart_from_email_not_set_up(client, users, client_row, vendors, db, monkeypatch):  # noqa: F811
    _email_set_up(monkeypatch)
    monkeypatch.setattr(client_mou, "send_email", lambda **kwargs: False)
    res = create(client, users["manager"], project_body(client_row, vendors))
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["mou_sent_at"] is None
    assert "failed" in body["mou_note"] and "not set up" not in body["mou_note"]
    actions = _actions(db, body["id"])
    assert "Client MOU email failed to send" in actions
    assert "Client MOU email not sent (email not set up)" not in actions

    res = client.post(f"/api/projects/{body['id']}/mou/send", headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert (res.json()["emailed"], res.json()["failed"]) == (False, True)


def test_an_mou_emailed_but_not_recorded_is_not_reported_as_unsent(client, users, client_row, vendors, db, monkeypatch):  # noqa: F811
    from app.routers import projects as projects_router  # noqa: PLC0415

    monkeypatch.setattr(client_mou, "send_email", lambda **kwargs: True)
    real_log_action = projects_router.log_action

    def failing_log_action(db_, user, action, *args, **kwargs):
        if action == "Emailed client MOU":
            raise RuntimeError("database went away")
        return real_log_action(db_, user, action, *args, **kwargs)

    monkeypatch.setattr(projects_router, "log_action", failing_log_action)
    res = create(client, users["manager"], project_body(client_row, vendors))
    assert res.status_code == 201, res.text
    note = res.json()["mou_note"]
    assert "was emailed" in note and "not sent" not in note
    assert db.get(Project, res.json()["id"]) is not None
