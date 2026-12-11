"""Optiminastic's Form 26AS, read with Sandbox (POST /it/ocr/form-26as/pdf), against clients' TDS."""

from datetime import date
from decimal import Decimal

import httpx
import pytest

from app.config import settings
from app.models import AuditLog, Client, Form26asStatement
from app.services import form_26as, sandbox_api
from app.services.agents import house_agent
from tests.conftest import auth_header
from tests.test_tds_checks import payment
from tests.test_taxation_registers import sale

PDF = ("26AS-2026-27.pdf", b"%PDF-1.4 form 26as", "application/pdf")
ACME_TAN = "MUMA12345B"
GLOBEX_TAN = "PNEG54321C"


@pytest.fixture(autouse=True)
def _local_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    monkeypatch.setattr(settings, "aws_s3_bucket", "")


def deductor(tan, name, deposited, deducted=None, paid="100000.00"):
    """A Part I row as Sandbox documents it (amounts are strings)."""
    return {"sr_no": "1", "name_of_deductor": name, "tan_of_deductor": tan, "total_amount_paid_credited": paid,
            "total_tax_deducted": deducted or deposited, "total_tds_deposited": deposited,
            "deduction_wise": [["1", "194J", "20-Jul-2026", "F", "15-Aug-2026", "", "1000.00", "100.00", "100.00"]]}


def statement(part_one, pan=None, fy="2026-2027"):
    """Sandbox's Form 26AS read answer."""
    return {"code": 200, "timestamp": 1700000000000, "transaction_id": "t-1", "data": {
        "pan": pan or settings.company_pan, "name": "OPTIMINASTIC", "financial_year": fy, "assessment_year": "2027-2028",
        "Part I": part_one, "Part II": [], "Part III": [], "Part IV": [], "Part V": [], "Part VI": [],
    }}


@pytest.fixture
def sandbox(monkeypatch):
    """Sandbox answering the 26AS read with ``answer`` (a dict body, or an int status)."""

    class Sandbox:
        answer: object = statement([deductor(ACME_TAN, "ACME TRADERS", "300.00")])
        calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        Sandbox.calls.append(request)
        if request.url.path == "/authenticate":
            return httpx.Response(200, json={"code": 200, "data": {"access_token": "tok"}})
        if isinstance(Sandbox.answer, int):
            return httpx.Response(Sandbox.answer, json={"code": Sandbox.answer, "message": "no"})
        return httpx.Response(200, json=Sandbox.answer)

    monkeypatch.setattr(sandbox_api, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(settings, "sandbox_api_key", "key")
    monkeypatch.setattr(settings, "sandbox_api_secret", "secret")
    sandbox_api.forget_token()
    Sandbox.calls = []
    yield Sandbox
    sandbox_api.forget_token()


@pytest.fixture
def clients(db):
    rows = [
        Client(business_name="Acme Traders", email="ap@acme.example", tan=ACME_TAN, agent_id=house_agent(db).id),
        Client(business_name="Globex", email="ap@globex.example", tan=GLOBEX_TAN, agent_id=house_agent(db).id),
        Client(business_name="No Tan Co", email="ap@notan.example", agent_id=house_agent(db).id),
    ]
    db.add_all(rows)
    db.commit()
    for c in rows:
        db.refresh(c)
    return rows


@pytest.fixture
def receipts(db, clients):
    acme, globex, no_tan = clients
    acme_inv = sale(db, acme, number="INV/1", invoice_date=date(2026, 5, 5))
    payment(db, acme_inv, date(2026, 6, 20), 100)  # Q1
    payment(db, acme_inv, date(2026, 8, 30), 200)  # Q2
    payment(db, acme_inv, date(2026, 10, 1), 50)  # Q3: after the statement's quarter
    globex_inv = sale(db, globex, number="INV/2", invoice_date=date(2026, 7, 5))
    payment(db, globex_inv, date(2026, 7, 20), 400)
    no_tan_inv = sale(db, no_tan, number="INV/3", invoice_date=date(2026, 7, 5))
    payment(db, no_tan_inv, date(2026, 7, 21), 70)


def upload(client, user, quarter=2, fy="2026-27", file=PDF):
    return client.post("/api/taxation/form-26as", headers=auth_header(user),
                       data={"financial_year": fy, "quarter": str(quarter)}, files={"file": file})


def reconciliation(client, user, statement_id):
    res = client.get(f"/api/taxation/form-26as/{statement_id}/reconciliation", headers=auth_header(user))
    assert res.status_code == 200, res.text
    return res.json()


# ---------- reading the statement ----------

@pytest.mark.parametrize("raw, value", [
    ("1,23,456.70", Decimal("123456.70")), ("300", Decimal("300.00")), ("", Decimal("0")), (None, Decimal("0")),
])
def test_26as_amounts(raw, value):
    assert form_26as.amount(raw) == value


@pytest.mark.parametrize("raw, start", [("2026-2027", 2026), ("2026-27", 2026), ("FY 2026-27", 2026), ("", None)])
def test_26as_financial_years(raw, start):
    assert form_26as.financial_year_start(raw) == start


def test_only_the_documented_totals_are_read():
    parsed = form_26as.parse(statement([deductor(ACME_TAN, "ACME", "1,000.00", deducted="1,200.00")])["data"])
    assert parsed.deductors == [form_26as.Deductor(ACME_TAN, "ACME", Decimal("100000.00"), Decimal("1200.00"),
                                                   Decimal("1000.00"))]


def test_the_pdf_is_sent_as_multipart_to_the_ocr_api(client, users, sandbox):
    assert upload(client, users["manager"]).status_code == 201
    sent = [c for c in sandbox.calls if c.url.path == form_26as.OCR_PATH][0]
    assert sent.method == "POST" and sent.headers["content-type"].startswith("multipart/form-data")
    assert b'name="file"' in sent.content and b"%PDF-1.4 form 26as" in sent.content
    assert sent.headers["authorization"] == "tok" and sent.headers["x-api-key"] == "key"


# ---------- uploading ----------

def test_uploading_keeps_the_totals_the_file_and_an_audit_entry(client, users, sandbox, db):
    res = upload(client, users["cfo"])
    assert res.status_code == 201, res.text
    got = res.json()
    assert (got["financial_year"], got["quarter"], got["deductors"], got["pan"]) == ("2026-27", 2, 1, settings.company_pan)
    log = db.query(AuditLog).filter(AuditLog.action == "Uploaded Form 26AS").one()
    assert log.detail == "Q2 2026-27, 1 deductors"
    file = client.get(f"/api/taxation/form-26as/{got['id']}/file", headers=auth_header(users["cfo"]))
    assert file.status_code == 200 and file.content == PDF[1]


def test_one_statement_per_quarter(client, users, sandbox):
    assert upload(client, users["manager"]).status_code == 201
    assert upload(client, users["manager"]).status_code == 409


def test_someone_elses_26as_is_refused(client, users, sandbox):
    sandbox.answer = statement([], pan="ABCPX1234Z")
    res = upload(client, users["manager"])
    assert res.status_code == 400 and "ABCPX1234Z" in res.json()["detail"]


def test_a_26as_for_another_year_is_refused(client, users, sandbox):
    sandbox.answer = statement([], fy="2025-2026")
    res = upload(client, users["manager"])
    assert res.status_code == 400 and "2025-2026" in res.json()["detail"]


def test_only_a_pdf_is_accepted(client, users, sandbox):
    res = upload(client, users["manager"], file=("26as.png", b"\x89PNG", "image/png"))
    assert res.status_code == 400


def test_an_unreadable_file_says_so(client, users, sandbox, db):
    sandbox.answer = 422
    res = upload(client, users["manager"])
    assert res.status_code == 422 and "could not read" in res.json()["detail"]
    assert db.query(Form26asStatement).count() == 0


def test_a_sandbox_outage_is_a_clear_503_not_a_500(client, users, sandbox, db):
    sandbox.answer = 503
    res = upload(client, users["manager"])
    assert res.status_code == 503 and "unavailable" in res.json()["detail"]
    assert db.query(Form26asStatement).count() == 0


def test_without_sandbox_reading_is_unavailable(client, users):
    res = upload(client, users["manager"])
    assert res.status_code == 503 and "not set up" in res.json()["detail"]


def test_mock_mode_reads_a_canned_statement_without_calling_sandbox(client, users, monkeypatch):
    def refuse(request):
        raise AssertionError("mock mode must not call Sandbox")

    monkeypatch.setattr(sandbox_api, "_transport", httpx.MockTransport(refuse))
    monkeypatch.setattr(settings, "sandbox_api_mock", True)
    res = upload(client, users["manager"])
    assert res.status_code == 201, res.text
    assert res.json()["deductors"] == 1


def test_the_finance_executive_cannot_upload(client, users, sandbox):
    assert upload(client, users["exec"]).status_code == 403


def test_removing_a_statement(client, users, sandbox, db):
    sid = upload(client, users["manager"]).json()["id"]
    res = client.delete(f"/api/taxation/form-26as/{sid}", headers=auth_header(users["manager"]))
    assert res.status_code == 204
    assert db.query(Form26asStatement).count() == 0
    assert client.get("/api/taxation/form-26as", headers=auth_header(users["manager"])).json() == []


# ---------- reconciliation ----------

def test_clients_are_matched_by_tan_year_to_the_quarter_end(client, users, sandbox, receipts):
    sandbox.answer = statement([
        deductor(ACME_TAN, "ACME TRADERS", "300.00"),  # Q1 100 + Q2 200: matched
        deductor(GLOBEX_TAN, "GLOBEX", "250.00"),  # 400 kept back, 250 deposited: short
        deductor("DELX99999Z", "SOMEONE ELSE", "90.00"),
    ])
    sid = upload(client, users["manager"]).json()["id"]
    got = reconciliation(client, users["manager"], sid)
    rows = {r["client_name"]: r for r in got["clients"]}
    acme, globex = rows["Acme Traders"], rows["Globex"]
    assert (acme["receipts_tds"], acme["deposited_tds"], acme["difference"], acme["status"]) == (300, 300, 0, "matched")
    assert (globex["receipts_tds"], globex["deposited_tds"], globex["difference"], globex["status"]) == (400, 250, -150, "short")
    assert acme["quarter_receipts_tds"] == 200
    assert acme["quarter_deposited_tds"] is None  # no Q1 statement to subtract
    assert [u["tan"] for u in got["unmatched"]] == ["DELX99999Z"]
    assert [(c["client_name"], c["receipts_tds"]) for c in got["clients_without_tan"]] == [("No Tan Co", 70)]


def test_a_client_missing_from_the_26as_is_flagged(client, users, sandbox, receipts):
    sandbox.answer = statement([deductor(ACME_TAN, "ACME TRADERS", "300.00")])
    sid = upload(client, users["manager"]).json()["id"]
    globex = next(r for r in reconciliation(client, users["manager"], sid)["clients"] if r["client_name"] == "Globex")
    assert (globex["deposited_tds"], globex["difference"], globex["status"]) == (None, -400, "not_in_26as")


def test_more_deposited_than_our_receipts_record_is_excess(client, users, sandbox, receipts):
    sandbox.answer = statement([deductor(ACME_TAN, "ACME TRADERS", "500.00")])
    sid = upload(client, users["manager"]).json()["id"]
    acme = next(r for r in reconciliation(client, users["manager"], sid)["clients"] if r["client_name"] == "Acme Traders")
    assert (acme["difference"], acme["status"]) == (200, "excess")


def test_the_quarters_deposit_comes_from_the_previous_statement(client, users, sandbox, receipts):
    sandbox.answer = statement([deductor(ACME_TAN, "ACME TRADERS", "100.00")])
    assert upload(client, users["manager"], quarter=1).status_code == 201
    sandbox.answer = statement([deductor(ACME_TAN, "ACME TRADERS", "260.00")])
    sid = upload(client, users["manager"], quarter=2).json()["id"]
    acme = next(r for r in reconciliation(client, users["manager"], sid)["clients"] if r["client_name"] == "Acme Traders")
    assert (acme["quarter_receipts_tds"], acme["quarter_deposited_tds"]) == (200, 160)
    assert acme["status"] == "short"


# ---------- clients' TAN ----------

def test_a_client_tan_is_validated_and_saved(client, users, clients):
    acme = clients[0]
    bad = client.patch(f"/api/clients/{acme.id}", json={"tan": "MUM12345B"}, headers=auth_header(users["manager"]))
    assert bad.status_code == 422
    ok = client.patch(f"/api/clients/{acme.id}", json={"tan": "mumb 12345 c"}, headers=auth_header(users["manager"]))
    assert ok.status_code == 200, ok.text
    assert ok.json()["tan"] == "MUMB12345C"
    cleared = client.patch(f"/api/clients/{acme.id}", json={"tan": ""}, headers=auth_header(users["manager"]))
    assert cleared.json()["tan"] is None
