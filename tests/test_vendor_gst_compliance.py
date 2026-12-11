"""GST on purchases: the vendor's GSTIN active on the invoice date and its GSTR-1 / GSTR-3B filed.

Sandbox is always the mock transport here, answering in its documented shapes:
POST /gst/compliance/public/gstin/search and POST /gst/compliance/public/gstrs/track.
"""

import json
from datetime import date

import httpx
import pytest

from app.config import settings
from app.models import AuditLog, Vendor, VendorInvoice
from app.services import gst_compliance, sandbox_api
from app.services.gst_compliance import ReturnPeriod
from app.services.numbering import business_date
from tests.conftest import assignment_for, auth_header
from tests.test_vendor_payouts import bill

GSTIN = "27AAGFQ1234C1ZO"
TODAY = date(2026, 12, 11)


@pytest.fixture
def vendor(db):
    v = Vendor(business_name="Quanta Research", email="ops@quanta.example", gst_number=GSTIN, is_verified=True)
    db.add(v)
    db.commit()
    db.refresh(v)
    return v


def registry(sts="Active", rgdt="01/07/2017", cxdt=""):
    """Sandbox's GSTIN search answer for a registered GSTIN (shape of its '200 Success' example)."""
    return {"code": 200, "timestamp": 1763446641000, "transaction_id": "t-1", "data": {
        "status_cd": "1",
        "data": {"gstin": GSTIN, "lgnm": "QUANTA RESEARCH LLP", "tradeNam": "Quanta Research", "sts": sts,
                 "rgdt": rgdt, "cxdt": cxdt, "dty": "Regular", "ctb": "Limited Liability Partnership",
                 "lstupdt": "01/04/2024", "nba": ["Supplier of Services"], "adadr": [], "einvoiceStatus": "No",
                 "pradr": {"addr": {"stcd": "Maharashtra", "pncd": "400013"}, "ntr": "Supplier of Services"}},
    }}


NOT_FOUND = {"code": 200, "timestamp": 1763446641000, "transaction_id": "t-2",
             "data": {"error": {"error_cd": "FO8000", "message": "No records found"}, "status_cd": "0"}}
NO_RETURNS = {"code": 200, "timestamp": 1763446641000, "transaction_id": "t-3",
              "data": {"error": {"error_code": "RET13510", "message": "No Record found for the provided Inputs"},
                       "status_cd": "0"}}


def filed_list(periods: list[str], types=("GSTR1", "GSTR3B")) -> dict:
    """Sandbox's track-returns answer listing these periods (MMYYYY) as filed."""
    rows = [{"arn": f"AA27{p}X", "dof": "15-01-2026", "mof": "ONLINE", "ret_prd": p, "rtntype": t,
             "status": "Filed", "valid": "Y"} for p in periods for t in types]
    return {"code": 200, "timestamp": 1763446641000, "transaction_id": "t-4", "data": {"data": {"EFiledlist": rows}}}


def fy_months(fy: str) -> list[str]:
    """Every return period (MMYYYY) of 'FY 2026-27'."""
    start = int(fy[3:7])
    return [f"{m:02d}{start}" for m in range(4, 13)] + [f"{m:02d}{start + 1}" for m in range(1, 4)]


@pytest.fixture
def sandbox(monkeypatch):
    """Sandbox answering the GSTIN search with ``search`` and track returns with ``track`` (fy -> body).

    An int answers that HTTP status. By default the GSTIN is active and every month is filed.
    """

    class Sandbox:
        search: object = registry()
        track: object = None  # None: every month of the asked year filed
        missing: set = set()  # periods (MMYYYY, rtntype) left out of the default answer
        calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        Sandbox.calls.append(request)
        path = request.url.path
        if path == "/authenticate":
            return httpx.Response(200, json={"code": 200, "data": {"access_token": "tok"}})
        answer = Sandbox.search if path == gst_compliance.SEARCH_PATH else Sandbox.track
        if path == gst_compliance.TRACK_PATH and answer is None:
            fy = request.url.params["financial_year"]
            body = filed_list(fy_months(fy))
            rows = body["data"]["data"]["EFiledlist"]
            body["data"]["data"]["EFiledlist"] = [r for r in rows if (r["ret_prd"], r["rtntype"]) not in Sandbox.missing]
            return httpx.Response(200, json=body)
        if isinstance(answer, int):
            return httpx.Response(answer, json={"code": answer, "message": "no"})
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(sandbox_api, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(settings, "sandbox_api_key", "key")
    monkeypatch.setattr(settings, "sandbox_api_secret", "secret")
    sandbox_api.forget_token()
    Sandbox.calls, Sandbox.missing = [], set()
    yield Sandbox
    sandbox_api.forget_token()


def calls_to(sandbox, path) -> list:
    return [c for c in sandbox.calls if c.url.path == path]


# ---------- which return periods must be filed by now ----------

def test_a_period_is_checked_only_once_its_gstr3b_is_due():
    # 11 Dec 2026: October's GSTR-3B was due on 20 Nov; November's is not due until 20 Dec.
    assert gst_compliance.due_periods(date(2026, 11, 5), TODAY, quarterly=False) == [ReturnPeriod(2026, 10)]


def test_the_invoice_month_and_the_latest_due_month_are_checked():
    assert gst_compliance.due_periods(date(2026, 9, 10), TODAY, quarterly=False) == [
        ReturnPeriod(2026, 9), ReturnPeriod(2026, 10)]


def test_a_quarterly_filer_is_checked_by_quarter():
    # The July to September quarter's GSTR-3B was due by 24 Oct; October to December's is not due yet.
    assert gst_compliance.due_periods(date(2026, 8, 1), TODAY, quarterly=True) == [ReturnPeriod(2026, 9)]
    assert gst_compliance.due_periods(date(2026, 11, 5), TODAY, quarterly=True) == [ReturnPeriod(2026, 9)]


def test_return_period_codes_labels_and_years():
    p = ReturnPeriod(2027, 2)
    assert (p.code, p.label, p.financial_year) == ("022027", "Feb 2027", "FY 2026-27")
    assert ReturnPeriod(2026, 4).financial_year == "FY 2026-27"


# ---------- the check ----------

def test_an_active_vendor_filing_its_returns_is_ok(sandbox):
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_OK, result.message
    assert "Sep 2026" in result.message and "Oct 2026" in result.message


def test_the_search_and_track_requests_follow_sandbox_docs(sandbox):
    gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    search = calls_to(sandbox, gst_compliance.SEARCH_PATH)[0]
    assert json.loads(search.content) == {"gstin": GSTIN}
    assert search.headers["authorization"] == "tok" and search.headers["x-api-key"] == "key"
    track = calls_to(sandbox, gst_compliance.TRACK_PATH)
    assert [c.url.params["financial_year"] for c in track] == ["FY 2026-27"]
    assert json.loads(track[0].content) == {"gstin": GSTIN}


def test_a_gstin_cancelled_before_the_invoice_date_is_flagged(sandbox):
    sandbox.search = registry(sts="Cancelled", cxdt="01/08/2026")
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_WARNING
    assert "Vendor GSTIN inactive on invoice date" in result.message and "01/08/2026" in result.message


def test_a_gstin_registered_after_the_invoice_date_is_flagged(sandbox):
    sandbox.search = registry(rgdt="01/10/2026")
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_WARNING
    assert "Vendor GSTIN inactive on invoice date" in result.message


def test_a_gstin_cancelled_after_the_invoice_date_is_still_noted(sandbox):
    sandbox.search = registry(sts="Cancelled", cxdt="01/11/2026")
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_WARNING
    assert "inactive on invoice date" not in result.message and "Cancelled from 01/11/2026" in result.message


def test_a_suspended_gstin_is_flagged(sandbox):
    sandbox.search = registry(sts="Suspended")
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_WARNING and "Suspended" in result.message


def test_a_gstin_not_in_the_registry_is_flagged(sandbox):
    sandbox.search = NOT_FOUND
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_WARNING and "not in the GST registry" in result.message


def test_a_missing_gstr3b_puts_input_tax_credit_at_risk(sandbox):
    sandbox.missing = {("102026", "GSTR3B")}
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_WARNING
    assert "Vendor has not filed GSTR-3B for Oct 2026: input tax credit at risk" in result.message
    assert "Sep 2026" not in result.message


def test_a_missing_gstr1_is_flagged(sandbox):
    sandbox.missing = {("092026", "GSTR1")}
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_WARNING
    assert "Vendor has not filed GSTR-1 for Sep 2026" in result.message


def test_no_returns_at_all_in_the_year_is_flagged(sandbox):
    sandbox.track = NO_RETURNS
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_WARNING
    assert "GSTR-3B for Oct 2026" in result.message


def test_a_quarterly_filer_is_not_flagged_for_the_months_inside_a_quarter(sandbox):
    sandbox.track = filed_list(["062026", "092026"])
    result = gst_compliance.check_gstin(GSTIN, date(2026, 8, 10), TODAY)
    assert result.status == gst_compliance.STATUS_OK, result.message


def test_a_sandbox_outage_makes_the_check_unavailable(sandbox):
    sandbox.search = 503
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_UNAVAILABLE
    assert result.message.startswith("Check unavailable")


def test_a_failed_filing_lookup_keeps_the_registry_warning(sandbox):
    sandbox.search = registry(sts="Cancelled", cxdt="01/08/2026")
    sandbox.track = 500
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_WARNING
    assert "inactive on invoice date" in result.message and "filing status unavailable" in result.message


def test_without_sandbox_the_check_is_unavailable():
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_UNAVAILABLE
    assert "not set up" in result.message


def test_mock_mode_answers_in_sandbox_shapes_without_calling_it(monkeypatch):
    def refuse(request):
        raise AssertionError("mock mode must not call Sandbox")

    monkeypatch.setattr(sandbox_api, "_transport", httpx.MockTransport(refuse))
    monkeypatch.setattr(settings, "sandbox_api_mock", True)
    result = gst_compliance.check_gstin(GSTIN, date(2026, 9, 10), TODAY)
    assert result.status == gst_compliance.STATUS_OK, result.message


# ---------- vendor invoices ----------

def test_recording_an_invoice_saves_the_check_on_it(client, users, vendor, sandbox, db):
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)])
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["gst_check_status"] == gst_compliance.STATUS_OK
    assert body["gst_checked_at"] and body["gst_check_message"]
    log = db.query(AuditLog).filter(AuditLog.action == "Checked vendor GST compliance").one()
    assert (log.entity_type, log.entity_id, log.detail) == ("VendorInvoice", body["id"], gst_compliance.STATUS_OK)


def test_a_warning_never_stops_an_invoice(client, users, vendor, sandbox):
    sandbox.search = registry(sts="Cancelled", cxdt="01/04/2020")
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)])
    assert res.status_code == 201, res.text
    assert res.json()["gst_check_status"] == gst_compliance.STATUS_WARNING
    assert "Vendor GSTIN inactive on invoice date" in res.json()["gst_check_message"]


def test_a_sandbox_outage_never_stops_an_invoice(client, users, vendor, sandbox):
    sandbox.search = 503
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)])
    assert res.status_code == 201, res.text
    assert res.json()["gst_check_status"] == gst_compliance.STATUS_UNAVAILABLE


def test_without_sandbox_the_invoice_says_check_unavailable(client, users, vendor):
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)])
    assert res.status_code == 201, res.text
    assert res.json()["gst_check_status"] == gst_compliance.STATUS_UNAVAILABLE


def test_an_invoice_without_a_gstin_is_not_checked(client, users, db, sandbox):
    v = Vendor(business_name="Small Shop", email="shop@small.example", is_verified=True)
    db.add(v)
    db.commit()
    res = bill(client, users["exec"], v.id, [(assignment_for(v.id), 1000)], gst_rate=0)
    assert res.status_code == 201, res.text
    assert res.json()["gst_check_status"] is None
    assert not calls_to(sandbox, gst_compliance.SEARCH_PATH)


def test_recheck_updates_the_invoice(client, users, vendor, sandbox, db):
    sandbox.search = 503
    inv_id = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)]).json()["id"]
    sandbox.search = registry()
    res = client.post(f"/api/vendors/invoices/{inv_id}/gst-check", headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert res.json()["gst_check_status"] == gst_compliance.STATUS_OK
    assert db.get(VendorInvoice, inv_id).gst_check_status == gst_compliance.STATUS_OK


def test_recheck_never_fails_when_sandbox_is_down(client, users, vendor, sandbox):
    inv_id = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)]).json()["id"]
    sandbox.search = 503
    res = client.post(f"/api/vendors/invoices/{inv_id}/gst-check", headers=auth_header(users["exec"]))
    assert res.status_code == 200, res.text
    assert res.json()["gst_check_status"] == gst_compliance.STATUS_UNAVAILABLE


def test_the_coordinator_cannot_run_the_check(client, users, vendor, sandbox):
    inv_id = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)]).json()["id"]
    res = client.post(f"/api/vendors/invoices/{inv_id}/gst-check", headers=auth_header(users["coordinator"]))
    assert res.status_code == 403


def test_the_check_uses_the_invoice_date(client, users, vendor, sandbox):
    # The helper dates invoices today; a GSTIN cancelled from the 1st of this month was not active then.
    month_start = business_date().replace(day=1)
    sandbox.search = registry(sts="Cancelled", cxdt=month_start.strftime("%d/%m/%Y"))
    res = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)])
    assert "inactive on invoice date" in res.json()["gst_check_message"]


def test_recording_a_bill_uses_the_short_timeout_and_recheck_the_full_one(client, users, vendor, sandbox):
    inv_id = bill(client, users["exec"], vendor.id, [(assignment_for(vendor.id), 10000)]).json()["id"]
    on_create = calls_to(sandbox, gst_compliance.SEARCH_PATH)[-1]
    assert on_create.extensions["timeout"]["read"] == gst_compliance.QUICK_TIMEOUT_SECONDS
    client.post(f"/api/vendors/invoices/{inv_id}/gst-check", headers=auth_header(users["exec"]))
    on_recheck = calls_to(sandbox, gst_compliance.SEARCH_PATH)[-1]
    assert on_recheck.extensions["timeout"]["read"] == sandbox_api.TIMEOUT_SECONDS
