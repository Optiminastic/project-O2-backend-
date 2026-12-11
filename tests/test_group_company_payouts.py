"""Payouts to a group company: the Finance Manager sees and signs them only at the Head of Finance stage."""

import pytest

from app.models import Vendor
from tests.conftest import assignment_for, auth_header
from tests.test_vendor_payouts import bill, payout

BELOW_TEN_LAKH = 5000
TEN_LAKH = 1_000_000

HOF = "Submitted for Head of Finance Approval"
CFO = "Submitted for CFO Approval"
CEO = "Submitted for CEO Approval"


@pytest.fixture
def group_vendor(db):
    v = Vendor(business_name="Optiminastic Labs", email="accounts@labs.example", gst_number="29AAGFQ1234C1Z5",
               commission_rate=0, is_verified=True, is_group_company=True)
    db.add(v)
    db.commit()
    db.refresh(v)
    return v


def group_payout(client, users, vendor, lines_per_bill, amount) -> dict:
    """Bills to the group vendor (one per entry of ``lines_per_bill``) and one CFO payout over them all."""
    code = assignment_for(vendor.id)
    ids = []
    for n, line_amount in enumerate(lines_per_bill, start=1):
        res = bill(client, users["cfo"], vendor.id, [(code, line_amount)], number=f"GC-{n}", commission_rate=0)
        assert res.status_code == 201, res.text
        ids.append(res.json()["id"])
    res = payout(client, users["cfo"], vendor.id, ids, amount)
    assert res.status_code == 201, res.text
    return res.json()


def listed(client, user) -> list[int]:
    return [a["id"] for a in client.get("/api/approvals", headers=auth_header(user)).json()]


def seen(client, user, approval_id) -> bool:
    res = client.get(f"/api/approvals/{approval_id}", headers=auth_header(user))
    assert res.status_code in (200, 404), res.text
    return res.status_code == 200


def queued(client, user) -> list[int]:
    body = client.get("/api/dashboard/summary", headers=auth_header(user)).json()
    return [a["id"] for a in body["approvals_queue"]]


def decide(client, user, approval_id, approve=True, comment=None):
    return client.post(f"/api/approvals/{approval_id}/decide", json={"approve": approve, "comment": comment},
                       headers=auth_header(user))


def assert_hidden_from_manager(client, users, approval_id):
    manager = users["manager"]
    assert approval_id not in listed(client, manager)
    assert not seen(client, manager, approval_id)
    assert approval_id not in queued(client, manager)
    assert decide(client, manager, approval_id).status_code == 404


def assert_open_to_manager(client, users, approval_id):
    manager = users["manager"]
    assert approval_id in listed(client, manager)
    assert seen(client, manager, approval_id)
    assert approval_id in queued(client, manager)


@pytest.mark.parametrize(
    ("bills", "amount", "later_stages"),
    [
        pytest.param([10000], BELOW_TEN_LAKH, [("cfo", CFO)], id="single-bill-below-ten-lakh"),
        pytest.param([500000, 450000], BELOW_TEN_LAKH, [("cfo", CFO)], id="multi-bill-below-ten-lakh"),
        pytest.param([900000], TEN_LAKH, [("cfo", CFO), ("ceo", CEO)], id="single-bill-ten-lakh"),
        pytest.param([500000, 450000], TEN_LAKH, [("cfo", CFO), ("ceo", CEO)], id="multi-bill-ten-lakh"),
    ],
)
def test_group_payout_goes_through_every_stage(client, users, group_vendor, bills, amount, later_stages):
    p = group_payout(client, users, group_vendor, bills, amount)
    assert (p["vendor_invoice_id"] is None) == (len(bills) > 1)

    # A draft: hidden from the Finance Manager.
    assert_hidden_from_manager(client, users, p["id"])
    assert client.post(f"/api/approvals/{p['id']}/submit", headers=auth_header(users["manager"])).status_code == 404

    res = client.post(f"/api/approvals/{p['id']}/submit", headers=auth_header(users["cfo"]))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == HOF

    # Waiting on the Head of Finance: the Finance Manager sees it, in the list, detail and dashboard, and signs it.
    assert_open_to_manager(client, users, p["id"])
    res = decide(client, users["manager"], p["id"])
    assert res.status_code == 200, res.text
    assert res.json()["status"] == later_stages[0][1]

    # Past their stage: hidden again.
    for signer, waiting in later_stages:
        assert_hidden_from_manager(client, users, p["id"])
        assert seen(client, users["cfo"], p["id"]) and seen(client, users["ceo"], p["id"])
        assert client.get(f"/api/approvals/{p['id']}", headers=auth_header(users["cfo"])).json()["status"] == waiting
        res = decide(client, users[signer], p["id"])
        assert res.status_code == 200, res.text

    assert res.json()["status"] == "Payment Ready"
    assert [s["state"] for s in res.json()["stages"]] == ["done"] * (1 + len(later_stages))
    assert_hidden_from_manager(client, users, p["id"])
    # Not the Finance Manager's to release, as it is hidden from them.
    res = client.post(f"/api/approvals/{p['id']}/release", json={}, headers=auth_header(users["manager"]))
    assert res.status_code == 404


def test_group_payout_rejected_by_the_head_of_finance_is_hidden_again(client, users, group_vendor):
    p = group_payout(client, users, group_vendor, [10000], BELOW_TEN_LAKH)
    client.post(f"/api/approvals/{p['id']}/submit", headers=auth_header(users["cfo"]))
    res = decide(client, users["manager"], p["id"], approve=False, comment="Wrong bank")
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "Head of Finance Rejected"
    assert_hidden_from_manager(client, users, p["id"])


def test_other_roles_never_see_a_group_payout(client, users, group_vendor):
    p = group_payout(client, users, group_vendor, [500000, 450000], BELOW_TEN_LAKH)
    client.post(f"/api/approvals/{p['id']}/submit", headers=auth_header(users["cfo"]))
    # FINANCE_EXECUTIVE cannot open approvals at all; on the dashboard the payout is left out.
    assert p["id"] not in queued(client, users["exec"])
    assert p["id"] not in queued(client, users["coordinator"])
