"""The dashboard's approvals queue lists what waits on the caller, filtered before it is cut."""

from app.models import ApprovalStatus, PaymentApproval
from app.routers.dashboard import APPROVALS_QUEUE_SIZE
from tests.conftest import auth_header


def waiting(db, raised_by, status: ApprovalStatus, count: int, name: str) -> list[int]:
    rows = [
        PaymentApproval(payee_name=f"{name} {n}", amount=1000, net_payable=1000, status=status, approval_round=1,
                        requested_by_id=raised_by.id)
        for n in range(count)
    ]
    db.add_all(rows)
    db.commit()
    return [r.id for r in rows]


def queue(client, user) -> list[dict]:
    res = client.get("/api/dashboard/summary", headers=auth_header(user))
    assert res.status_code == 200, res.text
    return res.json()["approvals_queue"]


def test_the_cfo_sees_their_payouts_even_behind_a_full_page_of_others(client, users, db):
    cfo_ids = waiting(db, users["exec"], ApprovalStatus.SUBMITTED_CFO, 1, "For CFO")
    # Newer payouts waiting on other stages would fill the list if it were cut first.
    waiting(db, users["exec"], ApprovalStatus.SUBMITTED_HOF, APPROVALS_QUEUE_SIZE + 1, "For HoF")
    waiting(db, users["exec"], ApprovalStatus.SUBMITTED_CEO, APPROVALS_QUEUE_SIZE + 1, "For CEO")

    cfo_queue = queue(client, users["cfo"])
    assert [a["id"] for a in cfo_queue] == cfo_ids
    assert {a["status"] for a in queue(client, users["ceo"])} == {"Submitted for CEO Approval"}
    assert len(queue(client, users["ceo"])) == APPROVALS_QUEUE_SIZE


def test_the_finance_manager_sees_their_stage_and_payouts_to_mark_paid(client, users, db):
    hof = waiting(db, users["exec"], ApprovalStatus.SUBMITTED_HOF, 1, "For HoF")
    ready = waiting(db, users["exec"], ApprovalStatus.PAYMENT_READY, 1, "Ready")
    waiting(db, users["exec"], ApprovalStatus.SUBMITTED_CFO, APPROVALS_QUEUE_SIZE + 1, "For CFO")
    # Raised by the Finance Manager: someone else must sign its Head of Finance stage.
    own = waiting(db, users["manager"], ApprovalStatus.SUBMITTED_HOF, 1, "Own")

    ids = {a["id"] for a in queue(client, users["manager"])}
    assert ids == set(hof + ready)
    assert not ids & set(own)


def test_others_still_see_every_pending_payout(client, users, db):
    ids = (waiting(db, users["exec"], ApprovalStatus.SUBMITTED_HOF, 1, "For HoF")
           + waiting(db, users["exec"], ApprovalStatus.SUBMITTED_CFO, 1, "For CFO"))
    waiting(db, users["exec"], ApprovalStatus.DRAFT, 1, "Draft")
    assert {a["id"] for a in queue(client, users["exec"])} == set(ids)
