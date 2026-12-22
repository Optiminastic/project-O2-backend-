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


def test_creating_a_project_does_not_email_the_mou(client, users, client_row, vendors, db, monkeypatch):  # noqa: F811
    """The MOU goes out from step 3 of the New project form, after vendors are assigned."""
    sent = []
    monkeypatch.setattr(client_mou, "send_email", lambda **kwargs: sent.append(kwargs) or True)
    res = create(client, users["manager"], project_body(client_row, vendors, contract_value=600000))
    assert res.status_code == 201, res.text
    body = res.json()
    assert sent == [] and body["mou_sent_at"] is None
    assert "Emailed client MOU" not in _actions(db, body["id"])


def test_sending_the_mou_emails_the_client_and_records_it(client, users, client_row, vendors, db, monkeypatch):  # noqa: F811
    sent = {}
    monkeypatch.setattr(client_mou, "send_email", lambda **kwargs: sent.update(kwargs) or True)
    body = create(client, users["manager"], project_body(client_row, vendors, contract_value=600000)).json()
    res = client.post(f"/api/projects/{body['id']}/mou/send", headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert res.json()["emailed"] is True
    assert sent["to_email"] == "accounts@acme.example"
    assert sent["attachments"][0][0] == "MOU-AXIS-Q4.pdf"
    assert "Emailed client MOU" in _actions(db, body["id"])


def _email_set_up(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_from_email", "noreply@example.com")


def test_a_failed_send_is_told_apart_from_email_not_set_up(client, users, client_row, vendors, db, monkeypatch):  # noqa: F811
    _email_set_up(monkeypatch)
    monkeypatch.setattr(client_mou, "send_email", lambda **kwargs: False)
    body = create(client, users["manager"], project_body(client_row, vendors)).json()
    res = client.post(f"/api/projects/{body['id']}/mou/send", headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert (res.json()["emailed"], res.json()["failed"]) == (False, True)
    actions = _actions(db, body["id"])
    assert "Client MOU email failed to send" in actions
    assert "Client MOU email not sent (email not set up)" not in actions


# ---------- Client MOU tab: the client's projects and the signed-MOU reminder ----------

def test_client_mou_tab_lists_every_project_with_its_mou_date(client, users, project, client_row, monkeypatch):
    h = auth_header(users["exec"])
    rows = client.get(f"/api/clients/{client_row.id}/mou/projects", headers=h).json()
    assert [(r["code"], r["mou_sent_at"]) for r in rows] == [("AXIS-Q4", None)]
    monkeypatch.setattr(client_mou, "send_email", lambda **kwargs: True)
    client.post(f"/api/projects/{project['id']}/mou/send", headers=auth_header(users["manager"]))
    rows = client.get(f"/api/clients/{client_row.id}/mou/projects", headers=h).json()
    assert rows[0]["mou_sent_at"] is not None


def test_reminder_needs_an_mou_already_sent(client, users, project, client_row):
    res = client.post(f"/api/clients/{client_row.id}/mou/remind", headers=auth_header(users["manager"]))
    assert res.status_code == 400
    assert "No MOU has been sent" in res.json()["detail"]


def test_reminder_emails_every_sent_mou_once(client, users, project, client_row, db, monkeypatch):
    row = db.get(Client, client_row.id)
    row.cc_emails = "cfo@acme.example"
    db.commit()
    sent = []
    monkeypatch.setattr(client_mou, "send_email", lambda **kwargs: sent.append(kwargs) or True)
    client.post(f"/api/projects/{project['id']}/mou/send", headers=auth_header(users["manager"]))
    sent.clear()
    res = client.post(f"/api/clients/{client_row.id}/mou/remind", headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert res.json() == {"to_email": "accounts@acme.example", "cc": ["cfo@acme.example"], "emailed": True,
                          "failed": False, "projects": 1}
    assert len(sent) == 1 and "AXIS-Q4" in sent[0]["text"]
    assert [a[0] for a in sent[0]["attachments"]] == ["MOU-AXIS-Q4.pdf"]
    actions = [a.action for a in db.query(AuditLog).filter(AuditLog.entity_type == "Client", AuditLog.entity_id == client_row.id)]
    assert "Emailed signed MOU reminder" in actions


def test_executives_cannot_send_the_reminder(client, users, client_row):
    assert client.post(f"/api/clients/{client_row.id}/mou/remind", headers=auth_header(users["exec"])).status_code == 403


def test_unknown_client_mou_projects_is_404(client, users):
    assert client.get("/api/clients/999999/mou/projects", headers=auth_header(users["manager"])).status_code == 404
