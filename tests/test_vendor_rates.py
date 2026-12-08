from app.services.numbering import business_date
from tests.conftest import auth_header
from tests.settlement_fixtures import code_for, participating_vendor, plain_vendor

BOTH = "Set both the bill share and the cash return fee, or neither."
COMMISSION = "This vendor is paid by bill share. Set Optiminastic keeps on payout to 0."


def _patch(client, user, vendor_id, body):
    return client.patch(f"/api/vendors/{vendor_id}", json=body, headers=auth_header(user))


def test_turning_the_flow_on_saves_both_rates(client, users, db):
    v = plain_vendor(db)
    res = _patch(client, users["manager"], v.id, {"bill_share_rate": 99, "cash_return_fee_rate": 1.4})
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["bill_share_rate"], body["cash_return_fee_rate"], body["in_cash_settlement"]) == (99, 1.4, True)


def test_rates_go_together(client, users, db):
    v = plain_vendor(db)
    res = _patch(client, users["manager"], v.id, {"bill_share_rate": 99})
    assert res.status_code == 400 and res.json()["detail"] == BOTH


def test_optiminastic_commission_must_be_zero_in_the_flow(client, users, db):
    v = plain_vendor(db)
    v.commission_rate = 2.0
    db.commit()
    res = _patch(client, users["manager"], v.id, {"bill_share_rate": 99, "cash_return_fee_rate": 1.4})
    assert res.status_code == 400 and res.json()["detail"] == COMMISSION


def test_setting_a_commission_on_a_participating_vendor_is_refused(client, users, db):
    v = participating_vendor(db)
    res = _patch(client, users["manager"], v.id, {"commission_rate": 1.0})
    assert res.status_code == 400 and res.json()["detail"] == COMMISSION


def test_leaving_the_flow_clears_both(client, users, db):
    v = participating_vendor(db)
    res = _patch(client, users["manager"], v.id, {"bill_share_rate": None, "cash_return_fee_rate": None})
    assert res.status_code == 200 and res.json()["in_cash_settlement"] is False


def test_finance_executive_cannot_set_rates(client, users, db):
    v = plain_vendor(db)
    res = _patch(client, users["exec"], v.id, {"bill_share_rate": 99, "cash_return_fee_rate": 1.4})
    assert res.status_code == 403


def test_rates_out_of_range_are_refused(client, users, db):
    v = plain_vendor(db)
    assert _patch(client, users["manager"], v.id, {"bill_share_rate": 101, "cash_return_fee_rate": 1.4}).status_code == 422
    assert _patch(client, users["manager"], v.id, {"bill_share_rate": 99, "cash_return_fee_rate": -1}).status_code == 422


def test_an_unrelated_edit_keeps_the_rates(client, users, db):
    v = participating_vendor(db)
    res = _patch(client, users["manager"], v.id, {"phone": "9876543210"})
    assert res.status_code == 200, res.text
    assert res.json()["in_cash_settlement"] is True


def test_a_bill_with_commission_for_a_participating_vendor_is_refused(client, users, db, client_row):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    body = {"vendor_id": v.id, "invoice_number": "B-1", "invoice_date": business_date().isoformat(),
            "lines": [{"assignment_id": code, "amount": 99}], "gst_rate": 18,
            "tds_section": "194C_FIRM", "commission_rate": 1.0}
    res = client.post("/api/vendors/invoices", json=body, headers=auth_header(users["manager"]))
    assert res.status_code == 400 and res.json()["detail"] == COMMISSION
