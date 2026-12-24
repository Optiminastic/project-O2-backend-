"""The Form 16A we issue vendors: one per vendor and quarter, checked against the TDS on their bills, emailed to them."""

import pytest

from app.config import settings
from app.models import AuditLog, VendorTdsCertificate
from app.services import vendor_tds_certificates as vendor16a
from app.services.numbering import FY_START_MONTH, business_date
from tests.conftest import assignment_for, auth_header
from tests.test_vendor_payouts import bill, vendor  # noqa: F401 - vendor is a fixture

PDF = ("Form16A-Vendor.pdf", b"%PDF-1.4 vendor form 16a", "application/pdf")
MONTHS_PER_QUARTER = 3
# A 10,000 bill under 194C (firm) has 2% TDS.
BILL_AMOUNT = 10000
BILL_TDS = 200


@pytest.fixture(autouse=True)
def _local_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    monkeypatch.setattr(settings, "aws_s3_bucket", "")


def this_quarter() -> tuple[str, int]:
    """The financial year and quarter of today's bills, as the bill helper dates them today."""
    today = business_date()
    start_year = today.year if today.month >= FY_START_MONTH else today.year - 1
    quarter = (today.month - FY_START_MONTH) % 12 // MONTHS_PER_QUARTER + 1
    return f"{start_year}-{str((start_year + 1) % 100).zfill(2)}", quarter


def upload(client, user, vendor_id, **fields):
    year, quarter = this_quarter()
    form = {"vendor_id": vendor_id, "financial_year": year, "quarter": quarter, "certificate_number": "VNDRA12345",
            "certificate_date": business_date().isoformat(), "tds_amount": BILL_TDS * 2, **fields}
    return client.post("/api/taxation/vendor-tds-certificates", headers=auth_header(user),
                       data={k: str(v) for k, v in form.items()}, files={"file": PDF})


@pytest.fixture
def bills(client, users, vendor):  # noqa: F811
    code = assignment_for(vendor.id)
    for n in (1, 2):
        res = bill(client, users["exec"], vendor.id, [(code, BILL_AMOUNT)], number=f"VB-{n}")
        assert res.status_code == 201, res.text
        assert res.json()["tds_amount"] == BILL_TDS


def test_a_matching_certificate_covers_the_quarters_bills(client, users, vendor, bills):  # noqa: F811
    res = upload(client, users["cfo"], vendor.id)
    assert res.status_code == 201, res.text
    got = res.json()
    assert (got["recorded_tds"], got["bills"], got["difference"], got["status"]) == (400, 2, 0, "matched")
    assert (got["vendor_name"], got["vendor_email"], got["emailed_at"]) == ("Quanta Research", "ops@quanta.example", None)


def test_a_short_certificate_shows_tds_not_yet_deposited(client, users, vendor, bills):  # noqa: F811
    got = upload(client, users["cfo"], vendor.id, tds_amount=BILL_TDS).json()
    assert (got["difference"], got["status"]) == (-200, "short")


def test_a_certificate_above_the_bills_means_a_bill_is_missing_tds(client, users, vendor, bills):  # noqa: F811
    got = upload(client, users["cfo"], vendor.id, tds_amount=500).json()
    assert (got["difference"], got["status"]) == (100, "excess")


def test_one_certificate_per_vendor_and_quarter(client, users, vendor, bills):  # noqa: F811
    assert upload(client, users["cfo"], vendor.id).status_code == 201
    res = upload(client, users["cfo"], vendor.id, certificate_number="ZZZZZ99999")
    assert res.status_code == 409 and "already recorded" in res.json()["detail"]


def test_a_bad_file_or_unknown_vendor_is_refused(client, users, vendor):  # noqa: F811
    year, quarter = this_quarter()
    form = {"vendor_id": vendor.id, "financial_year": year, "quarter": quarter, "certificate_number": "VNDRA12345",
            "certificate_date": business_date().isoformat(), "tds_amount": 100}
    res = client.post("/api/taxation/vendor-tds-certificates", headers=auth_header(users["cfo"]),
                      data={k: str(v) for k, v in form.items()}, files={"file": ("notes.txt", b"hi", "text/plain")})
    assert res.status_code == 400
    assert upload(client, users["cfo"], 999999).status_code == 404


def test_listing_downloading_and_removing(client, users, vendor, bills):  # noqa: F811
    h = auth_header(users["cfo"])
    cert_id = upload(client, users["cfo"], vendor.id).json()["id"]
    year, _ = this_quarter()
    rows = client.get(f"/api/taxation/vendor-tds-certificates?financial_year={year}", headers=h).json()
    assert [(r["id"], r["vendor_name"], r["status"]) for r in rows] == [(cert_id, "Quanta Research", "matched")]
    got = client.get(f"/api/taxation/vendor-tds-certificates/{cert_id}/file", headers=h)
    assert got.status_code == 200 and got.content == b"%PDF-1.4 vendor form 16a"
    assert client.delete(f"/api/taxation/vendor-tds-certificates/{cert_id}", headers=h).status_code == 204
    assert client.get("/api/taxation/vendor-tds-certificates", headers=h).json() == []


def test_sending_emails_the_vendor_with_the_file_and_records_when(client, users, vendor, bills, db, monkeypatch):  # noqa: F811
    sent = {}
    monkeypatch.setattr(vendor16a, "send_email", lambda **kwargs: sent.update(kwargs) or True)
    cert_id = upload(client, users["cfo"], vendor.id).json()["id"]
    res = client.post(f"/api/taxation/vendor-tds-certificates/{cert_id}/send", headers=auth_header(users["cfo"]))
    assert res.status_code == 200, res.text
    assert res.json() == {"to_email": "ops@quanta.example", "emailed": True, "failed": False}
    assert sent["to_email"] == "ops@quanta.example" and "VNDRA12345" in sent["text"]
    assert sent["attachments"] == [("Form16A-Vendor.pdf", b"%PDF-1.4 vendor form 16a", "application/pdf")]
    assert db.get(VendorTdsCertificate, cert_id).emailed_at is not None
    actions = [a.action for a in db.query(AuditLog).filter_by(entity_type="Vendor", entity_id=vendor.id)]
    assert "Emailed vendor Form 16A" in actions


def test_sending_without_email_set_up_records_nothing(client, users, vendor, bills, db):  # noqa: F811
    cert_id = upload(client, users["cfo"], vendor.id).json()["id"]
    res = client.post(f"/api/taxation/vendor-tds-certificates/{cert_id}/send", headers=auth_header(users["cfo"]))
    assert res.json() == {"to_email": "ops@quanta.example", "emailed": False, "failed": False}
    assert db.get(VendorTdsCertificate, cert_id).emailed_at is None


def test_only_taxation_roles_manage_vendor_certificates(client, users, vendor):  # noqa: F811
    # The Compliance Manager works on Taxation; with no bills the certificate simply reads as excess.
    res = upload(client, users["compliance"], vendor.id)
    assert res.status_code == 201 and res.json()["status"] == "excess"
    for name in ("exec", "coordinator", "manager"):
        assert upload(client, users[name], vendor.id, certificate_number="OTHER00001").status_code == 403
        assert client.get("/api/taxation/vendor-tds-certificates", headers=auth_header(users[name])).status_code == 403
