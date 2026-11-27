"""A client's MOU and proposal: one file of each, uploaded, downloaded, replaced and removed."""

import pytest

from app.config import settings
from app.models import AuditLog
from tests.conftest import auth_header

PDF = ("MOU-Acme.pdf", b"%PDF-1.4 mou", "application/pdf")


@pytest.fixture(autouse=True)
def _local_uploads(tmp_path, monkeypatch):
    # Keep test files out of the real upload folder and off S3.
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    monkeypatch.setattr(settings, "aws_s3_bucket", "")


def doc_url(client_id: int, kind: str) -> str:
    return f"/api/clients/{client_id}/documents/{kind}"


@pytest.mark.parametrize("kind", ["mou", "proposal"])
def test_upload_and_download(client, users, client_row, kind):
    url, h = doc_url(client_row.id, kind), auth_header(users["manager"])
    assert client.get(url, headers=h).status_code == 404

    res = client.post(url, headers=h, files={"file": PDF})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body[f"{kind}_name"] == "MOU-Acme.pdf"
    assert f"{kind}_path" not in body  # stored paths are never exposed

    got = client.get(url, headers=h)
    assert got.status_code == 200 and got.content == b"%PDF-1.4 mou"
    assert client.get(f"/api/clients/{client_row.id}", headers=h).json()[f"{kind}_name"] == "MOU-Acme.pdf"


def test_mou_and_proposal_are_kept_apart(client, users, client_row):
    h = auth_header(users["manager"])
    client.post(doc_url(client_row.id, "mou"), headers=h, files={"file": PDF})
    res = client.post(doc_url(client_row.id, "proposal"), headers=h,
                      files={"file": ("proposal.png", b"\x89PNG demo", "image/png")})
    assert (res.json()["mou_name"], res.json()["proposal_name"]) == ("MOU-Acme.pdf", "proposal.png")
    assert client.get(doc_url(client_row.id, "mou"), headers=h).content == b"%PDF-1.4 mou"
    assert client.get(doc_url(client_row.id, "proposal"), headers=h).content == b"\x89PNG demo"


def test_replace_serves_the_new_file(client, users, client_row):
    url, h = doc_url(client_row.id, "mou"), auth_header(users["manager"])
    client.post(url, headers=h, files={"file": PDF})
    res = client.post(url, headers=h, files={"file": ("MOU-v2.pdf", b"%PDF-1.4 v2", "application/pdf")})
    assert res.status_code == 200 and res.json()["mou_name"] == "MOU-v2.pdf"
    assert client.get(url, headers=h).content == b"%PDF-1.4 v2"


def test_remove(client, users, client_row):
    url, h = doc_url(client_row.id, "proposal"), auth_header(users["cfo"])
    assert client.delete(url, headers=h).status_code == 404  # nothing to remove yet
    client.post(url, headers=h, files={"file": PDF})
    assert client.delete(url, headers=h).status_code == 204
    assert client.get(url, headers=h).status_code == 404
    assert client.get(f"/api/clients/{client_row.id}", headers=h).json()["proposal_name"] is None


def test_upload_and_removal_are_audited(client, users, client_row, db):
    url, h = doc_url(client_row.id, "mou"), auth_header(users["manager"])
    client.post(url, headers=h, files={"file": PDF})
    client.delete(url, headers=h)
    actions = [a.action for a in db.query(AuditLog).filter(AuditLog.entity_type == "Client").order_by(AuditLog.id)]
    assert actions[-2:] == ["Uploaded client MOU", "Removed client MOU"]


def test_unknown_kind_is_rejected(client, users, client_row):
    h = auth_header(users["manager"])
    res = client.post(doc_url(client_row.id, "contract"), headers=h, files={"file": PDF})
    assert res.status_code == 422
    assert client.get(doc_url(client_row.id, "contract"), headers=h).status_code == 422
    assert client.delete(doc_url(client_row.id, "contract"), headers=h).status_code == 422


def test_wrong_file_type_and_empty_file_are_rejected(client, users, client_row):
    url, h = doc_url(client_row.id, "mou"), auth_header(users["manager"])
    bad = client.post(url, headers=h, files={"file": ("notes.txt", b"hello", "text/plain")})
    assert bad.status_code == 400
    empty = client.post(url, headers=h, files={"file": ("empty.pdf", b"", "application/pdf")})
    assert empty.status_code == 400
    assert client.get(url, headers=h).status_code == 404


def test_file_over_the_size_limit_is_rejected(client, users, client_row, monkeypatch):
    from app.routers import clients as clients_router

    monkeypatch.setattr(clients_router, "MAX_DOCUMENT_BYTES", 4)
    res = client.post(doc_url(client_row.id, "mou"), headers=auth_header(users["manager"]), files={"file": PDF})
    assert res.status_code == 400


def test_unknown_client_is_not_found(client, users):
    res = client.post(doc_url(999999, "mou"), headers=auth_header(users["manager"]), files={"file": PDF})
    assert res.status_code == 404


@pytest.mark.parametrize("role", ["exec", "coordinator"])
def test_only_client_editors_may_upload_or_remove(client, users, client_row, role):
    url = doc_url(client_row.id, "mou")
    client.post(url, headers=auth_header(users["manager"]), files={"file": PDF})
    h = auth_header(users[role])
    assert client.post(url, headers=h, files={"file": PDF}).status_code == 403
    assert client.delete(url, headers=h).status_code == 403
    # Anyone signed in can read the client, and so download its files.
    assert client.get(url, headers=h).status_code == 200


def test_download_needs_sign_in(client, users, client_row):
    url = doc_url(client_row.id, "mou")
    client.post(url, headers=auth_header(users["manager"]), files={"file": PDF})
    assert client.get(url).status_code == 401
