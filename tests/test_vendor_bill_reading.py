"""Reading a vendor's bill with the AI model, the bill defaults a bill made by the agent relies on, and the paid date."""

import json
from datetime import date, timedelta

import httpx
import pytest

from app.assistant import llm
from app.models import ProjectVendorService, Vendor
from app.services.numbering import business_date
from tests.conftest import assignment_for, auth_header
from tests.test_vendor_payouts import bill, payout, second_code

PDF = ("B-77.pdf", b"%PDF-1.4 demo bill", "application/pdf")


@pytest.fixture
def vendor(db):
    # A Maharashtra vendor (state 27, as ours) that usually deducts TDS under 194J.
    v = Vendor(business_name="Quanta Research", email="ops@quanta.example", gst_number="27AAGFQ1234C1ZO",
               commission_rate=10, is_verified=True, default_tds_section="194J_PROFESSIONAL")
    db.add(v)
    db.commit()
    db.refresh(v)
    return v


@pytest.fixture
def model(monkeypatch):
    """The AI model, answering with whatever ``model.reply`` holds. ``model.sent`` keeps the last request."""

    class Model:
        reply: object = {}
        sent: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        Model.sent = json.loads(request.content)
        content = Model.reply if isinstance(Model.reply, str) else json.dumps(Model.reply)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr(llm.settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(llm, "_transport", httpx.MockTransport(handler))
    return Model


def read(client, user, vendor_id, file=PDF):
    return client.post(f"/api/vendors/{vendor_id}/invoices/read", headers=auth_header(user), files={"file": file})


def code_of(db, assignment_id: int) -> str:
    return db.get(ProjectVendorService, assignment_id).code


# ---------- reading a bill ----------

def test_a_bill_is_read_into_the_form_fields(client, users, vendor, db, model):
    first = assignment_for(vendor.id)
    second = second_code(db, vendor.id)
    model.reply = {
        "invoice_number": "QR/24-25/077", "invoice_date": business_date().isoformat(),
        "supplier_gstin": "27aagfq1234c1zo ", "supplier_name": "Quanta  Research LLP", "supplier_address": "Pune",
        "gst_rate": 18,
        "lines": [
            {"code": code_of(db, first), "description": "Research", "amount": 4000},
            {"code": code_of(db, first).lower(), "description": "Research, part two", "amount": 1000},
            {"code": code_of(db, second), "description": "Survey", "amount": 2500.456},
        ],
    }
    res = read(client, users["exec"], vendor.id)
    assert res.status_code == 200, res.text
    got = res.json()
    assert (got["invoice_number"], got["supplier_gstin"], got["supplier_name"], got["gst_rate"]) == (
        "QR/24-25/077", "27AAGFQ1234C1ZO", "Quanta Research LLP", 18)
    # Lines on the same code are added together; the project follows from the codes.
    assert [(line["assignment_id"], line["amount"]) for line in got["lines"]] == [(first, 5000), (second, 2500.46)]
    assert got["project_id"] is not None and got["notes"] == []
    # The file went to the model, with the vendor's codes to choose from.
    parts = model.sent["messages"][0]["content"]
    assert parts[1]["type"] == "file" and parts[1]["file"]["file_data"].startswith("data:application/pdf;base64,")
    assert code_of(db, first) in parts[0]["text"]


def test_values_that_fail_the_checks_come_back_empty(client, users, vendor, model):
    assignment_for(vendor.id)
    model.reply = "```json\n" + json.dumps({
        "invoice_number": "X-1", "invoice_date": (date.today() + timedelta(days=3)).isoformat(),
        "supplier_gstin": "not a gstin", "gst_rate": 17,
        "lines": [{"code": "MADE-UP-CODE", "description": "Consulting", "amount": 900}, {"code": None, "amount": -5}],
    }) + "\n```"
    got = read(client, users["exec"], vendor.id).json()
    assert (got["invoice_date"], got["supplier_gstin"], got["gst_rate"], got["project_id"]) == (None, None, None, None)
    # An unknown code is never kept; the line stays for the user to place, and a negative amount is dropped.
    assert got["lines"] == [{"assignment_id": None, "code": None, "service_title": None, "description": "Consulting", "amount": 900}]
    assert "could not be matched" in got["notes"][0]


def test_an_image_bill_is_sent_as_an_image(client, users, vendor, model):
    model.reply = {"invoice_number": "IMG-1", "lines": []}
    assert read(client, users["exec"], vendor.id, ("bill.png", b"\x89PNG demo", "image/png")).status_code == 200
    part = model.sent["messages"][0]["content"][1]
    assert part["type"] == "image_url" and part["image_url"]["url"].startswith("data:image/png;base64,")


def test_an_unreadable_reply_is_422(client, users, vendor, model):
    model.reply = "Sorry, I cannot read that."
    res = read(client, users["exec"], vendor.id)
    assert res.status_code == 422 and "could not be read" in res.json()["detail"]


def test_reading_checks_the_file_and_the_set_up(client, users, vendor, monkeypatch):
    assert read(client, users["exec"], vendor.id, ("notes.txt", b"hi", "text/plain")).status_code == 400
    assert read(client, users["exec"], vendor.id, ("empty.pdf", b"", "application/pdf")).status_code == 400
    monkeypatch.setattr(llm.settings, "openrouter_api_key", "")
    assert read(client, users["exec"], vendor.id).status_code == 503


def test_a_model_failure_is_502(client, users, vendor, monkeypatch):
    monkeypatch.setattr(llm.settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(llm, "_transport", httpx.MockTransport(lambda r: httpx.Response(500, json={})))
    assert read(client, users["exec"], vendor.id).status_code == 502


def test_reading_saves_nothing_and_needs_a_bill_role(client, users, vendor, model):
    model.reply = {"lines": []}
    assert read(client, users["exec"], vendor.id).status_code == 200
    assert client.get("/api/vendors/invoices/all", headers=auth_header(users["exec"])).json() == []
    assert read(client, users["coordinator"], vendor.id).status_code == 403


# ---------- defaults for a bill made without the form ----------

def test_a_bill_without_a_tds_section_uses_the_vendors_usual_one(client, users, vendor):
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)], tds_section=None)
    assert res.status_code == 201, res.text
    assert (res.json()["tds_section"], res.json()["tds_rate"]) == ("194J_PROFESSIONAL", 10)


def test_igst_follows_the_suppliers_state(client, users, vendor):
    code = assignment_for(vendor.id)
    # Same state as ours: CGST + SGST, even if asked for IGST.
    same = bill(client, users["exec"], vendor.id, [(code, 1000)], number="B-1", is_interstate=True).json()
    assert (same["is_interstate"], same["cgst"], same["igst"]) == (False, 90, 0)
    # A supplier GSTIN from Karnataka on the bill: IGST, even if not ticked.
    res = bill(client, users["exec"], vendor.id, [(code, 1000)], number="B-2", supplier_gstin="29AAGFQ1234C1ZK")
    assert res.status_code == 201, res.text
    other = res.json()
    assert (other["is_interstate"], other["igst"]) == (True, 180)


# ---------- the date the vendor was paid ----------

def test_a_bill_shows_when_the_vendor_was_last_paid(client, users, vendor):
    b = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)]).json()
    assert b["last_paid_at"] is None
    p = payout(client, users["manager"], vendor.id, [b["id"]], 5000).json()
    client.post(f"/api/approvals/{p['id']}/submit", headers=auth_header(users["manager"]))
    client.post(f"/api/approvals/{p['id']}/ceo", json={"approve": True}, headers=auth_header(users["ceo"]))
    # Approved but not yet released: not paid.
    listed = client.get("/api/vendors/invoices/all", headers=auth_header(users["exec"])).json()
    assert listed[0]["last_paid_at"] is None
    res = client.post(f"/api/approvals/{p['id']}/release", json={"payment_reference": "UTR5001"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    listed = client.get("/api/vendors/invoices/all", headers=auth_header(users["exec"])).json()
    assert listed[0]["last_paid_at"] is not None


# ---------- the supplier's GSTIN, checked with the GST registry ----------


def _registry(monkeypatch, status_code=200, status="Active"):
    """The GST registry answering for any GSTIN; ``calls`` counts lookups."""
    from app.config import settings
    from app.routers import gst

    calls = []

    def answer(gstin):
        calls.append(gstin)
        return status_code, {"success": status_code == 200, "data": {"gstin": gstin, "status": status}}

    monkeypatch.setattr(settings, "gst_api_mock", True)
    monkeypatch.setattr(gst, "_call_gstverify", answer)
    return calls


def test_an_active_supplier_gstin_is_accepted(client, users, vendor, monkeypatch):
    calls = _registry(monkeypatch)
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 1000)])
    assert res.status_code == 201, res.text
    assert calls == ["27AAGFQ1234C1ZO"]


@pytest.mark.parametrize("status", ["Cancelled", "Suspended"])
def test_a_supplier_gstin_that_is_not_active_is_refused(client, users, vendor, monkeypatch, status):
    _registry(monkeypatch, status=status)
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 1000)])
    assert res.status_code == 400 and f"is {status} in the GST registry" in res.json()["detail"]


def test_a_supplier_gstin_missing_from_the_registry_is_refused(client, users, vendor, monkeypatch):
    _registry(monkeypatch, status_code=404)
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 1000)], supplier_gstin="29AAGFQ1234C1ZK")
    assert res.status_code == 400 and "29AAGFQ1234C1ZK is not in the GST registry" in res.json()["detail"]


def test_a_registry_outage_does_not_block_the_invoice(client, users, vendor, monkeypatch):
    from app.config import settings
    from app.routers import gst

    def down(gstin):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(settings, "gst_api_mock", True)
    monkeypatch.setattr(gst, "_call_gstverify", down)
    assert bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 1000)]).status_code == 201
    _registry(monkeypatch, status_code=503)
    assert bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 1000)], number="B-9").status_code == 201


def test_without_a_registry_set_up_nothing_is_checked(client, users, vendor, monkeypatch):
    from app.routers import gst

    calls = []
    monkeypatch.setattr(gst, "_call_gstverify", lambda g: calls.append(g) or (200, {}))
    assert bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 1000)]).status_code == 201
    assert calls == []
