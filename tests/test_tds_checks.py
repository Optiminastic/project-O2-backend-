"""TDS checks: the vendor's PAN (inoperative or invalid means TDS at 20%) and clients' Form 16A."""

import json
from datetime import date, timedelta

import httpx
import pytest

from app.config import settings
from app.models import Payment, Vendor
from app.models.mixins import utcnow
from app.services import pan_check, sandbox_api
from app.services.client_tds_certificates import quarter_period
from tests.conftest import assignment_for, auth_header
from tests.test_taxation_registers import sale
from tests.test_vendor_payouts import bill

PDF = ("Form16A-Q2.pdf", b"%PDF-1.4 form 16a", "application/pdf")


@pytest.fixture(autouse=True)
def _local_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    monkeypatch.setattr(settings, "aws_s3_bucket", "")


@pytest.fixture
def vendor(db):
    v = Vendor(business_name="Quanta Research", email="ops@quanta.example", gst_number="27AAGFQ1234C1ZO",
               is_verified=True)
    db.add(v)
    db.commit()
    db.refresh(v)
    return v


@pytest.fixture
def sandbox(monkeypatch):
    """Sandbox, answering the PAN search with ``sandbox.search`` (a dict for data, or an int status)."""

    class Sandbox:
        search: object = {"status": "valid", "aadhaar_seeding_status": "y"}
        calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        Sandbox.calls.append(request)
        if request.url.path == "/authenticate":
            return httpx.Response(200, json={"code": 200, "data": {"access_token": "tok"}})
        if isinstance(Sandbox.search, int):
            return httpx.Response(Sandbox.search, json={"code": Sandbox.search, "message": "no"})
        return httpx.Response(200, json={"code": 200, "data": Sandbox.search})

    monkeypatch.setattr(sandbox_api, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(settings, "sandbox_api_key", "key")
    monkeypatch.setattr(settings, "sandbox_api_secret", "secret")
    sandbox_api.forget_token()
    Sandbox.calls = []
    yield Sandbox
    sandbox_api.forget_token()


def searches(sandbox) -> list:
    return [c for c in sandbox.calls if c.url.path == "/kyc/pan/search"]


# ---------- the PAN status ----------

@pytest.mark.parametrize("data, status", [
    ({"status": "valid", "aadhaar_seeding_status": "y"}, pan_check.PAN_OPERATIVE),
    ({"status": "valid", "aadhaar_seeding_status": "na"}, pan_check.PAN_OPERATIVE),  # companies need no Aadhaar
    ({"status": "valid", "aadhaar_seeding_status": "n"}, pan_check.PAN_INOPERATIVE),
    ({"status": "invalid"}, pan_check.PAN_INVALID),
    ({}, None),
])
def test_status_from_the_pan_search(data, status):
    assert pan_check.status_from_search(data) == status


@pytest.mark.parametrize("section, status, rate", [
    (2.0, pan_check.PAN_OPERATIVE, 2.0),
    (2.0, None, 2.0),  # never checked: the section's rate
    (2.0, pan_check.PAN_INOPERATIVE, 20.0),
    (10.0, pan_check.PAN_INVALID, 20.0),
    (0.0, pan_check.PAN_INVALID, 0.0),  # no TDS on the section: none on the vendor either
])
def test_tds_rate_for_the_pan(section, status, rate):
    assert pan_check.tds_rate_for(section, status) == rate


def test_the_search_sends_the_pan_inside_the_gstin_with_consent(sandbox, vendor, db):
    assert pan_check.check_vendor(db, vendor) == pan_check.PAN_OPERATIVE
    sent = searches(sandbox)[0]
    assert sent.headers["authorization"] == "tok" and sent.headers["x-api-key"] == "key"
    body = json.loads(sent.content)
    assert body["pan"] == "AAGFQ1234C" and body["consent"] == "y"
    assert body["@entity"] == "in.co.sandbox.kyc.pan_search.request"


# ---------- vendor invoices ----------

def test_an_inoperative_pan_deducts_tds_at_twenty_percent(client, users, vendor, sandbox):
    sandbox.search = {"status": "valid", "aadhaar_seeding_status": "n"}
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)])
    assert res.status_code == 201, res.text
    assert (res.json()["tds_rate"], res.json()["tds_amount"]) == (20, 2000)


def test_an_operative_pan_keeps_the_section_rate(client, users, vendor, sandbox):
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)])
    assert res.status_code == 201, res.text
    assert (res.json()["tds_rate"], res.json()["tds_amount"]) == (2, 200)


def test_without_sandbox_the_section_rate_applies(client, users, vendor):
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)])
    assert res.status_code == 201, res.text
    assert res.json()["tds_rate"] == 2


def test_a_sandbox_outage_never_stops_an_invoice(client, users, vendor, sandbox):
    sandbox.search = 503
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)])
    assert res.status_code == 201, res.text
    assert res.json()["tds_rate"] == 2


def test_a_recent_result_is_reused_not_looked_up_again(client, users, vendor, sandbox, db):
    a = assignment_for(vendor.id)
    assert bill(client, users["exec"], vendor.id, [(a, 1000)], number="B-1").status_code == 201
    assert bill(client, users["exec"], vendor.id, [(a, 1000)], number="B-2").status_code == 201
    assert len(searches(sandbox)) == 1


def test_an_old_result_is_looked_up_again(client, users, vendor, sandbox, db):
    vendor.pan_status = pan_check.PAN_INOPERATIVE
    vendor.pan_checked_at = utcnow() - pan_check.PAN_CHECK_MAX_AGE - timedelta(days=1)
    db.commit()
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)])
    assert res.json()["tds_rate"] == 2  # linked to Aadhaar since
    assert len(searches(sandbox)) == 1


def test_changing_the_pan_forgets_the_last_check(client, users, vendor, db):
    vendor.pan_status = pan_check.PAN_INOPERATIVE
    vendor.pan_checked_at = utcnow()
    db.commit()
    res = client.patch(f"/api/vendors/{vendor.id}", json={"gst_number": "27AAACT2727Q1ZW"}, headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert (res.json()["pan_status"], res.json()["pan_checked_at"]) == (None, None)


# ---------- checking a vendor's PAN by hand ----------

def check(client, user, vendor_id):
    return client.post(f"/api/vendors/{vendor_id}/pan-check", headers=auth_header(user))


def test_check_now_saves_the_result_on_the_vendor(client, users, vendor, sandbox):
    sandbox.search = {"status": "invalid"}
    res = check(client, users["exec"], vendor.id)
    assert res.status_code == 200, res.text
    assert res.json()["pan_status"] == "invalid" and res.json()["pan_checked_at"]


def test_check_now_needs_sandbox(client, users, vendor):
    res = check(client, users["exec"], vendor.id)
    assert res.status_code == 400 and "not set up" in res.json()["detail"]


def test_check_now_says_when_sandbox_is_down(client, users, vendor, sandbox):
    sandbox.search = 503
    assert check(client, users["exec"], vendor.id).status_code == 502


def test_check_now_needs_a_pan(client, users, db, sandbox):
    v = Vendor(business_name="Small Freelancer", email="me@free.example")
    db.add(v)
    db.commit()
    assert check(client, users["exec"], v.id).status_code == 400


def sign_ins(sandbox) -> int:
    return len([c for c in sandbox.calls if c.url.path == "/authenticate"])


def test_the_token_is_reused_and_renewed_once_when_refused(sandbox):
    assert pan_check.lookup("AAGFQ1234C") == pan_check.PAN_OPERATIVE
    assert pan_check.lookup("AAGFQ1234C") == pan_check.PAN_OPERATIVE
    assert sign_ins(sandbox) == 1  # one sign-in for both
    sandbox.search = 403
    assert pan_check.lookup("AAGFQ1234C") is None  # refused again after a fresh token: given up
    assert sign_ins(sandbox) == 2


# ---------- clients' Form 16A ----------

def payment(db, invoice, day: date, tds: float) -> Payment:
    p = Payment(invoice_id=invoice.id, amount=1000, tds_deducted=tds, payment_date=day, bank_name="HDFC")
    db.add(p)
    db.commit()
    return p


def upload(client, user, client_id, **fields):
    form = {"client_id": client_id, "financial_year": "2026-27", "quarter": 2, "certificate_number": "ABCDE12345",
            "certificate_date": "2026-11-15", "tds_amount": 300, **fields}
    return client.post("/api/taxation/client-tds-certificates", headers=auth_header(user),
                       data={k: str(v) for k, v in form.items()}, files={"file": PDF})


@pytest.fixture
def receipts(db, client_row):
    inv = sale(db, client_row, number="INV/1", invoice_date=date(2026, 7, 5))
    return [
        payment(db, inv, date(2026, 7, 20), 100),
        payment(db, inv, date(2026, 9, 30), 200),
        payment(db, inv, date(2026, 10, 1), 50),  # the next quarter
    ]


def test_quarters_of_a_financial_year():
    assert (quarter_period("2026-27", 1).start, quarter_period("2026-27", 1).end) == (date(2026, 4, 1), date(2026, 7, 1))
    assert (quarter_period("2026-27", 3).start, quarter_period("2026-27", 3).end) == (date(2026, 10, 1), date(2027, 1, 1))
    assert (quarter_period("2026-27", 4).start, quarter_period("2026-27", 4).end) == (date(2027, 1, 1), date(2027, 4, 1))


def test_a_matching_certificate_covers_the_quarters_receipts(client, users, client_row, receipts, db):
    res = upload(client, users["manager"], client_row.id)
    assert res.status_code == 201, res.text
    got = res.json()
    assert (got["recorded_tds"], got["receipts"], got["difference"], got["status"]) == (300, 2, 0, "matched")
    for p in receipts:
        db.refresh(p)
    assert [p.tds_certificate_number for p in receipts] == ["ABCDE12345", "ABCDE12345", None]


def test_a_short_certificate_shows_tds_the_client_did_not_deposit(client, users, client_row, receipts):
    got = upload(client, users["manager"], client_row.id, tds_amount=250).json()
    assert (got["difference"], got["status"]) == (-50, "short")


def test_a_certificate_above_the_receipts_means_a_receipt_is_missing_tds(client, users, client_row, receipts):
    got = upload(client, users["manager"], client_row.id, tds_amount=400).json()
    assert (got["difference"], got["status"]) == (100, "excess")


def test_within_a_rupee_counts_as_matching(client, users, client_row, receipts):
    assert upload(client, users["manager"], client_row.id, tds_amount=300.8).json()["status"] == "matched"


def test_one_certificate_per_client_and_quarter(client, users, client_row, receipts):
    assert upload(client, users["manager"], client_row.id).status_code == 201
    res = upload(client, users["manager"], client_row.id, certificate_number="ZZZZZ99999")
    assert res.status_code == 409 and "already recorded" in res.json()["detail"]


def test_the_certificate_cannot_predate_its_quarter(client, users, client_row, receipts):
    res = upload(client, users["manager"], client_row.id, certificate_date="2026-06-30")
    assert res.status_code == 400


def test_a_bad_financial_year_is_refused(client, users, client_row):
    assert upload(client, users["manager"], client_row.id, financial_year="2026-28").status_code == 422


def test_listing_downloading_and_removing(client, users, client_row, receipts, db):
    h = auth_header(users["manager"])
    cert_id = upload(client, users["manager"], client_row.id).json()["id"]
    rows = client.get("/api/taxation/client-tds-certificates?financial_year=2026-27", headers=h).json()
    assert [(r["id"], r["client_name"], r["status"]) for r in rows] == [(cert_id, "Acme Traders", "matched")]
    got = client.get(f"/api/taxation/client-tds-certificates/{cert_id}/file", headers=h)
    assert got.status_code == 200 and got.content == b"%PDF-1.4 form 16a"

    assert client.delete(f"/api/taxation/client-tds-certificates/{cert_id}", headers=h).status_code == 204
    assert client.get("/api/taxation/client-tds-certificates", headers=h).json() == []
    db.refresh(receipts[0])
    assert receipts[0].tds_certificate_number is None


def test_coordinators_cannot_record_certificates(client, users, client_row):
    assert upload(client, users["coordinator"], client_row.id).status_code == 403
