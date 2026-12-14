"""Tiered payout approvals: Head of Finance and CFO, plus the CEO from Rs 10 lakh."""

from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError, InternalError, ProgrammingError

from app.models import ApprovalStatus, AuditLog, PaymentApproval, UserRole
from app.models.approval import PayoutStageApproval
from app.services.approval import CEO_SIGNOFF_THRESHOLD, STAGE_CEO, STAGE_CFO, STAGE_HEAD_OF_FINANCE, required_stages
from tests.approval_helpers import approve_all_stages, second_head_of_finance
from tests.conftest import _make_user, auth_header

BELOW_THRESHOLD = 999_999.99
AT_THRESHOLD = 1_000_000


def raise_payout(client, users, amount) -> dict:
    # Raised by another Finance Manager, so the standard manager can sign the Head of Finance stage
    # (whoever raised a payout cannot sign that stage: maker-checker).
    res = client.post("/api/approvals", json={"payee_name": "Quanta Labs", "amount": amount},
                      headers=auth_header(second_head_of_finance()))
    assert res.status_code == 201, res.text
    return res.json()


def submit(client, users, approval_id):
    return client.post(f"/api/approvals/{approval_id}/submit", headers=auth_header(users["manager"]))


def decide(client, user, approval_id, approve=True, comment=None):
    return client.post(f"/api/approvals/{approval_id}/decide", json={"approve": approve, "comment": comment},
                       headers=auth_header(user))


def stage_view(body) -> list[tuple[str, str, str | None]]:
    return [(s["label"], s["state"], s["approver_name"]) for s in body["stages"]]


# ---------- the plan ----------


def test_threshold_is_ten_lakh_in_decimal():
    assert CEO_SIGNOFF_THRESHOLD == Decimal("1000000")


@pytest.mark.parametrize(
    ("amount", "stages"),
    [
        (Decimal("1"), (STAGE_HEAD_OF_FINANCE, STAGE_CFO)),
        (Decimal("999999.99"), (STAGE_HEAD_OF_FINANCE, STAGE_CFO)),
        (Decimal("1000000"), (STAGE_HEAD_OF_FINANCE, STAGE_CFO, STAGE_CEO)),
        (Decimal("2500000.50"), (STAGE_HEAD_OF_FINANCE, STAGE_CFO, STAGE_CEO)),
    ],
)
def test_stages_follow_the_amount(amount, stages):
    assert required_stages(amount) == stages


# ---------- below 10 lakh: Head of Finance, then CFO ----------


def test_below_ten_lakh_needs_head_of_finance_then_cfo(client, users):
    p = raise_payout(client, users, BELOW_THRESHOLD)
    res = submit(client, users, p["id"])
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "Submitted for Head of Finance Approval"
    assert stage_view(body) == [("Head of Finance", "waiting", None), ("CFO", "pending", None)]

    # Out of order or the wrong role: refused.
    assert decide(client, users["cfo"], p["id"]).status_code == 403
    assert decide(client, users["ceo"], p["id"]).status_code == 403

    body = decide(client, users["manager"], p["id"]).json()
    assert body["status"] == "Submitted for CFO Approval"
    assert stage_view(body) == [("Head of Finance", "done", "Manager"), ("CFO", "waiting", None)]
    assert body["stages"][0]["approved_at"]

    assert decide(client, users["manager"], p["id"]).status_code == 403
    assert decide(client, users["ceo"], p["id"]).status_code == 403

    body = decide(client, users["cfo"], p["id"]).json()
    assert body["status"] == "Payment Ready"
    assert stage_view(body) == [("Head of Finance", "done", "Manager"), ("CFO", "done", "Cfo")]


def test_the_ceo_route_does_not_skip_the_new_stages(client, users):
    p = raise_payout(client, users, AT_THRESHOLD)
    submit(client, users, p["id"])
    res = client.post(f"/api/approvals/{p['id']}/ceo", json={"approve": True}, headers=auth_header(users["ceo"]))
    assert res.status_code == 403
    assert client.get(f"/api/approvals/{p['id']}", headers=auth_header(users["ceo"])).json()["status"] == \
        "Submitted for Head of Finance Approval"


# ---------- from 10 lakh: Head of Finance, CFO, then CEO ----------


def test_ten_lakh_and_above_also_needs_the_ceo(client, users):
    p = raise_payout(client, users, AT_THRESHOLD)
    body = submit(client, users, p["id"]).json()
    assert [s["label"] for s in body["stages"]] == ["Head of Finance", "CFO", "CEO"]

    decide(client, users["manager"], p["id"])
    body = decide(client, users["cfo"], p["id"]).json()
    assert body["status"] == "Submitted for CEO Approval"
    assert stage_view(body)[2] == ("CEO", "waiting", None)

    body = decide(client, users["ceo"], p["id"]).json()
    assert body["status"] == "Payment Ready"
    assert [s["state"] for s in body["stages"]] == ["done", "done", "done"]
    decisions = [a["decision"] for a in body["actions"]]
    assert decisions == [
        "Submitted for Head of Finance Approval", "Head of Finance Approved", "CFO Approved", "CEO Approved",
        "Payment Ready",
    ]


def test_the_ceo_can_also_use_the_ceo_route_for_their_stage(client, users):
    p = raise_payout(client, users, AT_THRESHOLD)
    submit(client, users, p["id"])
    decide(client, users["manager"], p["id"])
    decide(client, users["cfo"], p["id"])
    res = client.post(f"/api/approvals/{p['id']}/ceo", json={"approve": True}, headers=auth_header(users["ceo"]))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "Payment Ready"


# ---------- maker-checker ----------


def test_whoever_raised_a_payout_cannot_sign_its_head_of_finance_stage(client, users, db):
    res = client.post("/api/approvals", json={"payee_name": "Quanta Labs", "amount": BELOW_THRESHOLD},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 201, res.text
    p = res.json()
    submit(client, users, p["id"])

    res = decide(client, users["manager"], p["id"])
    assert res.status_code == 403
    assert "maker-checker" in res.json()["detail"] and "raised this payout" in res.json()["detail"]
    res = decide(client, users["manager"], p["id"], approve=False, comment="Wrong bank")
    assert res.status_code == 403
    assert db.get(PaymentApproval, p["id"]).status == ApprovalStatus.SUBMITTED_HOF

    # Another Head of Finance signs it.
    other = _make_user(db, "manager2@optiminastic.com", UserRole.FINANCE_MANAGER)
    assert decide(client, other, p["id"]).json()["status"] == "Submitted for CFO Approval"


# ---------- one person, one stage ----------


def test_one_person_cannot_approve_two_stages(client, users, db):
    p = raise_payout(client, users, BELOW_THRESHOLD)
    submit(client, users, p["id"])
    assert decide(client, users["manager"], p["id"]).status_code == 200

    # The Head of Finance is promoted to CFO mid-flow: still cannot sign the next stage.
    manager = db.merge(users["manager"])
    manager.role = UserRole.CFO
    db.commit()
    res = decide(client, manager, p["id"])
    assert res.status_code == 400
    assert "already approved" in res.json()["detail"]


def test_a_stage_cannot_be_signed_twice_in_the_database(db, users):
    approval = PaymentApproval(payee_name="Quanta", amount=10, net_payable=10, approval_round=1)
    db.add(approval)
    db.flush()
    for user in (users["manager"], users["exec"]):
        db.add(PayoutStageApproval(approval_id=approval.id, round=1, stage=STAGE_HEAD_OF_FINANCE, user_id=user.id,
                                   approver_name=user.name, approver_role=user.role.value))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_one_person_cannot_hold_two_stages_in_the_database(db, users):
    approval = PaymentApproval(payee_name="Quanta", amount=10, net_payable=10, approval_round=1)
    db.add(approval)
    db.flush()
    manager = users["manager"]
    for stage in (STAGE_HEAD_OF_FINANCE, STAGE_CFO):
        db.add(PayoutStageApproval(approval_id=approval.id, round=1, stage=stage, user_id=manager.id,
                                   approver_name=manager.name, approver_role=manager.role.value))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


# ---------- records ----------


def test_each_stage_is_recorded_insert_only_and_audited(client, users, db):
    p = raise_payout(client, users, AT_THRESHOLD)
    approve_all_stages(client, users, p["id"])

    rows = db.query(PayoutStageApproval).filter_by(approval_id=p["id"]).order_by(PayoutStageApproval.id).all()
    assert [(r.stage, r.user_id, r.round) for r in rows] == [
        (STAGE_HEAD_OF_FINANCE, users["manager"].id, 1), (STAGE_CFO, users["cfo"].id, 1), (STAGE_CEO, users["ceo"].id, 1),
    ]
    assert all(r.created_at for r in rows)

    audits = db.query(AuditLog).filter_by(entity_type="PaymentApproval", entity_id=p["id"]).all()
    actions = [a.action for a in audits]
    for label in ("Head of Finance", "CFO", "CEO"):
        assert f"Approved payout ({label} stage)" in actions

    rows[0].comment = "changed"
    with pytest.raises((InternalError, ProgrammingError), match="insert-only"):
        db.flush()
    db.rollback()
    db.delete(db.get(PayoutStageApproval, rows[0].id))
    with pytest.raises((InternalError, ProgrammingError), match="insert-only"):
        db.flush()
    db.rollback()


# ---------- rejection ----------


def test_head_of_finance_rejection_needs_a_reason_and_can_be_resubmitted(client, users):
    p = raise_payout(client, users, BELOW_THRESHOLD)
    submit(client, users, p["id"])
    assert decide(client, users["manager"], p["id"], approve=False).status_code == 422

    body = decide(client, users["manager"], p["id"], approve=False, comment="Wrong bank").json()
    assert body["status"] == "Head of Finance Rejected"
    assert body["actions"][-1]["decision"] == "Head of Finance Rejected"
    assert body["actions"][-1]["comments"] == "Wrong bank"

    # Resubmitted, it starts again at the Head of Finance: the same people can sign afresh.
    body = submit(client, users, p["id"]).json()
    assert body["status"] == "Submitted for Head of Finance Approval"
    assert stage_view(body) == [("Head of Finance", "waiting", None), ("CFO", "pending", None)]
    approve_all_stages_after_submit(client, users, p["id"], ["manager", "cfo"])


def test_cfo_rejection_sends_the_payout_back_and_the_new_round_starts_over(client, users):
    p = raise_payout(client, users, AT_THRESHOLD)
    submit(client, users, p["id"])
    decide(client, users["manager"], p["id"])
    body = decide(client, users["cfo"], p["id"], approve=False, comment="Hold for now").json()
    assert body["status"] == "CFO Rejected"
    assert body["cfo_comment"] == "Hold for now"

    body = submit(client, users, p["id"]).json()
    assert [s["state"] for s in body["stages"]] == ["waiting", "pending", "pending"]
    approve_all_stages_after_submit(client, users, p["id"], ["manager", "cfo", "ceo"])


def test_ceo_rejection_keeps_todays_behaviour(client, users):
    p = raise_payout(client, users, AT_THRESHOLD)
    submit(client, users, p["id"])
    decide(client, users["manager"], p["id"])
    decide(client, users["cfo"], p["id"])
    body = decide(client, users["ceo"], p["id"], approve=False, comment="Too high").json()
    assert body["status"] == "CEO Rejected"
    assert body["ceo_comment"] == "Too high"
    assert submit(client, users, p["id"]).json()["status"] == "Submitted for Head of Finance Approval"


def approve_all_stages_after_submit(client, users, approval_id, signers):
    for name in signers:
        res = decide(client, users[name], approval_id)
        assert res.status_code == 200, res.text
    assert res.json()["status"] == "Payment Ready"


# ---------- payouts already waiting for the CEO when this shipped ----------


def make_legacy_waiting_for_ceo(db, amount) -> int:
    """A payout submitted under the old single sign-off: status Submitted for CEO, round 0, no stages."""
    approval = PaymentApproval(payee_name="Old Payee", amount=amount, net_payable=amount,
                               status=ApprovalStatus.SUBMITTED_CEO)
    db.add(approval)
    db.commit()
    return approval.id


@pytest.mark.parametrize("amount", [BELOW_THRESHOLD, AT_THRESHOLD])
def test_a_payout_already_waiting_for_the_ceo_is_approved_by_the_ceo_alone(client, users, db, amount):
    approval_id = make_legacy_waiting_for_ceo(db, amount)
    body = client.get(f"/api/approvals/{approval_id}", headers=auth_header(users["ceo"])).json()
    assert stage_view(body) == [("CEO", "waiting", None)]

    assert decide(client, users["manager"], approval_id).status_code == 403
    assert decide(client, users["cfo"], approval_id).status_code == 403
    body = decide(client, users["ceo"], approval_id).json()
    assert body["status"] == "Payment Ready"
    assert stage_view(body) == [("CEO", "done", "Ceo")]


def test_a_legacy_payout_still_works_through_the_ceo_route(client, users, db):
    approval_id = make_legacy_waiting_for_ceo(db, BELOW_THRESHOLD)
    res = client.post(f"/api/approvals/{approval_id}/ceo", json={"approve": True}, headers=auth_header(users["ceo"]))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "Payment Ready"


def test_a_rejected_legacy_payout_follows_the_new_stages_when_resubmitted(client, users, db):
    approval_id = make_legacy_waiting_for_ceo(db, BELOW_THRESHOLD)
    decide(client, users["ceo"], approval_id, approve=False, comment="Redo")
    body = submit(client, users, approval_id).json()
    assert body["status"] == "Submitted for Head of Finance Approval"


# ---------- release: the bank reference is optional ----------


def test_release_without_a_bank_reference(client, users, db):
    p = raise_payout(client, users, BELOW_THRESHOLD)
    approve_all_stages(client, users, p["id"])
    res = client.post(f"/api/approvals/{p['id']}/release", json={}, headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "Payment Released"
    assert body["payment_reference"] is None
    assert body["actions"][-1]["decision"] == "Payment Released"


def test_release_with_a_blank_bank_reference_stores_none(client, users):
    p = raise_payout(client, users, BELOW_THRESHOLD)
    approve_all_stages(client, users, p["id"])
    res = client.post(f"/api/approvals/{p['id']}/release", json={"payment_reference": " "},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert res.json()["payment_reference"] is None


def test_release_still_keeps_a_bank_reference_when_given(client, users):
    p = raise_payout(client, users, BELOW_THRESHOLD)
    approve_all_stages(client, users, p["id"])
    res = client.post(f"/api/approvals/{p['id']}/release", json={"payment_reference": "utr 123456"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert res.json()["payment_reference"] == "UTR123456"


def test_a_payout_cannot_be_released_before_its_last_stage(client, users):
    p = raise_payout(client, users, AT_THRESHOLD)
    submit(client, users, p["id"])
    decide(client, users["manager"], p["id"])
    decide(client, users["cfo"], p["id"])
    res = client.post(f"/api/approvals/{p['id']}/release", json={}, headers=auth_header(users["manager"]))
    assert res.status_code == 400


# ---------- what is waiting ----------


def test_payouts_in_any_stage_count_as_pending_on_the_dashboard(client, users):
    first = raise_payout(client, users, BELOW_THRESHOLD)
    submit(client, users, first["id"])
    second = raise_payout(client, users, BELOW_THRESHOLD)
    submit(client, users, second["id"])
    decide(client, users["manager"], second["id"])
    # A Finance Executive signs no stage, so their queue lists every pending payout
    # (approvers see only their own stage: tests/test_dashboard_approvals.py).
    summary = client.get("/api/dashboard/summary", headers=auth_header(users["exec"])).json()
    assert summary["pending_approvals"] == 2
    assert {a["status"] for a in summary["approvals_queue"]} == {
        "Submitted for Head of Finance Approval", "Submitted for CFO Approval",
    }


def test_the_list_shows_each_payouts_stages(client, users):
    p = raise_payout(client, users, AT_THRESHOLD)
    submit(client, users, p["id"])
    listed = client.get("/api/approvals", headers=auth_header(users["manager"])).json()
    assert [s["role"] for s in listed[0]["stages"]] == ["FINANCE_MANAGER", "CFO", "ADMIN_CEO"]
