"""Profit: client invoices less vendor invoices, and the projects under the 9.4% CEO alert or the 1% minimum."""

import pytest

from app.models import ClientInvoice, InvoiceStatus, Vendor
from app.services.numbering import business_date
from app.services.profit import level_of, profit_rate
from tests.conftest import assignment_for, auth_header, default_service_id, project_id_for
from tests.test_vendor_payouts import bill


def _client_invoice(db, client_row, taxable, status=InvoiceStatus.SENT, number="INV/P1"):
    db.add(ClientInvoice(client_id=client_row.id, agent_id=client_row.agent_id, service_id=default_service_id(),
                         project_id=project_id_for(client_row), status=status, invoice_number=number,
                         invoice_date=business_date(), taxable_value=taxable, gst_amount=taxable * 0.18,
                         total_amount=taxable * 1.18))
    db.commit()


def _vendor_invoice(client, users, db, client_row, amount):
    v = Vendor(business_name="Profit Vendor", email="pv@profit.example", is_verified=True)
    db.add(v)
    db.commit()
    res = bill(client, users["exec"], v.id, [(assignment_for(v.id, client_row.id), amount)], number="PV-1")
    assert res.status_code == 201, res.text


@pytest.mark.parametrize(("billed", "cost", "rate", "level"), [
    (100000, 80000, 20.0, None),
    (100000, 91000, 9.0, "below_alert"),
    (100000, 90600, 9.4, None),  # exactly at the alert rate is not under it
    (100000, 99500, 0.5, "below_minimum"),
    (100000, 120000, -20.0, "below_minimum"),
    (0, 5000, None, "below_minimum"),  # costs with nothing billed yet
    (0, 0, None, None),
])
def test_rate_and_level(billed, cost, rate, level):
    assert profit_rate(billed, cost) == rate
    assert level_of(billed, cost) == level


def test_profit_for_the_month_and_the_low_profit_projects(client, users, db, client_row):
    _client_invoice(db, client_row, 100000)
    _client_invoice(db, client_row, 50000, status=InvoiceStatus.CANCELLED, number="INV/P2")  # not counted
    _vendor_invoice(client, users, db, client_row, 95000)
    res = client.get("/api/dashboard/profit", headers=auth_header(users["ceo"]))
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["alert_rate"], body["minimum_rate"]) == (9.4, 1.0)
    assert (body["invoice_taxable"], body["invoice_gst"], body["invoice_total"]) == (100000, 18000, 118000)
    assert (body["vendor_cost"], body["profit"], body["profit_rate"]) == (95000, 5000, 5.0)
    [project] = body["low_profit_projects"]
    assert (project["project_id"], project["profit"], project["profit_rate"], project["level"]) == (
        project_id_for(client_row), 5000, 5.0, "below_alert")
    assert project["client_name"] == client_row.business_name


def test_a_healthy_project_raises_no_alert(client, users, db, client_row):
    _client_invoice(db, client_row, 100000)
    _vendor_invoice(client, users, db, client_row, 50000)
    body = client.get("/api/dashboard/profit", headers=auth_header(users["cfo"])).json()
    assert body["profit_rate"] == 50.0 and body["low_profit_projects"] == []


@pytest.mark.parametrize("role", ["manager", "exec", "coordinator"])
def test_only_the_ceo_and_cfo_see_profit(client, users, role):
    assert client.get("/api/dashboard/profit", headers=auth_header(users[role])).status_code == 403
