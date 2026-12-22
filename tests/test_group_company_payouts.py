"""Payouts to a group company: the OM, CM and Finance Manager see and sign them only at their own stage."""

import pytest

from app.models import UserRole, Vendor
from tests.approval_helpers import second_user
from tests.conftest import assignment_for, auth_header
from tests.test_vendor_payouts import bill, payout

OM = "Submitted for OM Approval"
CM = "Submitted for CM Approval"
HOF = "Submitted for Head of Finance Approval"
CFO = "Submitted for CFO Approval"
ADMIN = "Submitted for CEO Approval"
# Roles that see a group payout only while it waits on their own stage.
STAGE_ONLY = ("coordinator", "compliance", "manager")
# Enough agreed cost on the group vendor's code for the largest payout below.
AGREED_COST = 20_000_000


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
    code = assignment_for(vendor.id, agreed_cost=AGREED_COST)
    ids = []
    for n, line_amount in enumerate(lines_per_bill, start=1):
        res = bill(client, users["cfo"], vendor.id, [(code, line_amount)], number=f"GC-{n}", commission_rate=0)
        assert res.status_code == 201, res.text
        ids.append(res.json()["id"])
    # Raised by a second CFO, so the standard CFO may sign the CFO stage (maker-checker).
    res = payout(client, second_user(UserRole.CFO, "cfo2@optiminastic.com"), vendor.id, ids, amount)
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


def assert_hidden_from(client, users, name, approval_id):
    user = users[name]
    assert approval_id not in listed(client, user)
    assert not seen(client, user, approval_id)
    assert approval_id not in queued(client, user)
    assert decide(client, user, approval_id).status_code == 404


def assert_open_to(client, users, name, approval_id):
    user = users[name]
    assert approval_id in listed(client, user)
    assert seen(client, user, approval_id)
    assert approval_id in queued(client, user)


@pytest.mark.parametrize(
    ("bills", "amount", "stages"),
    [
        pytest.param([10000], 5000, [("coordinator", OM)], id="single-bill-up-to-one-lakh"),
        pytest.param([500000, 450000], 950000, [("coordinator", OM), ("compliance", CM)], id="multi-bill-ten-lakh"),
        pytest.param([4000000], 4000000, [("coordinator", OM), ("compliance", CM), ("manager", HOF)],
                     id="single-bill-fifty-lakh"),
        pytest.param([6000000, 5000000], 11000000,
                     [("coordinator", OM), ("compliance", CM), ("manager", HOF), ("cfo", CFO), ("ceo", ADMIN)],
                     id="multi-bill-above-one-crore"),
    ],
)
def test_group_payout_goes_through_every_stage(client, users, group_vendor, bills, amount, stages):
    p = group_payout(client, users, group_vendor, bills, amount)
    assert (p["vendor_invoice_id"] is None) == (len(bills) > 1)

    # A draft: hidden from every stage-only approver.
    for name in STAGE_ONLY:
        assert_hidden_from(client, users, name, p["id"])
    assert client.post(f"/api/approvals/{p['id']}/submit", headers=auth_header(users["manager"])).status_code == 404

    res = client.post(f"/api/approvals/{p['id']}/submit", headers=auth_header(users["cfo"]))
    assert res.status_code == 200, res.text

    for signer, waiting in stages:
        assert client.get(f"/api/approvals/{p['id']}", headers=auth_header(users["cfo"])).json()["status"] == waiting
        assert seen(client, users["cfo"], p["id"]) and seen(client, users["ceo"], p["id"])
        # Only the stage-only approver whose stage it is sees it, in the list, detail and dashboard.
        for name in STAGE_ONLY:
            if name == signer:
                assert_open_to(client, users, name, p["id"])
            else:
                assert_hidden_from(client, users, name, p["id"])
        res = decide(client, users[signer], p["id"])
        assert res.status_code == 200, res.text

    assert res.json()["status"] == "Payment Ready"
    assert [s["state"] for s in res.json()["stages"]] == ["done"] * len(stages)
    for name in STAGE_ONLY:
        assert_hidden_from(client, users, name, p["id"])
    # Not the Finance Manager's to release, as it is hidden from them.
    res = client.post(f"/api/approvals/{p['id']}/release", json={}, headers=auth_header(users["manager"]))
    assert res.status_code == 404


def test_group_payout_rejected_by_the_om_is_hidden_again(client, users, group_vendor):
    p = group_payout(client, users, group_vendor, [10000], 5000)
    client.post(f"/api/approvals/{p['id']}/submit", headers=auth_header(users["cfo"]))
    res = decide(client, users["coordinator"], p["id"], approve=False, comment="Wrong bank")
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "OM Rejected"
    assert_hidden_from(client, users, "coordinator", p["id"])


def test_other_roles_never_see_a_group_payout(client, users, group_vendor):
    p = group_payout(client, users, group_vendor, [500000, 450000], 950000)
    client.post(f"/api/approvals/{p['id']}/submit", headers=auth_header(users["cfo"]))
    # FINANCE_EXECUTIVE cannot open approvals at all; on the dashboard the payout is left out.
    assert p["id"] not in queued(client, users["exec"])
    # Waiting on the OM: the CM and Finance Manager do not see it yet.
    assert p["id"] not in queued(client, users["compliance"])
    assert p["id"] not in queued(client, users["manager"])
