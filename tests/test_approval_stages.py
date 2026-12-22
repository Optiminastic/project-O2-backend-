"""Payout approvals by the approval table: OM, CM, Head of Finance, CFO and Admin, by amount."""

from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError, InternalError, ProgrammingError

from app.models import ApprovalStatus, AuditLog, PaymentApproval, UserRole
from app.models.approval import PayoutStageApproval
from app.services.approval import (
    SCHEME_OLD_CHAIN, STAGE_CEO, STAGE_CFO, STAGE_CM, STAGE_HEAD_OF_FINANCE, STAGE_OM, required_stages,
)
from tests.approval_helpers import approve_all_stages, second_head_of_finance
from tests.conftest import _make_user, auth_header

ONE_LAKH = 100_000
TEN_LAKH = 1_000_000
FIFTY_LAKH = 5_000_000
ONE_CRORE = 10_000_000
ALL_SIGNERS = ["coordinator", "compliance", "manager", "cfo", "ceo"]


def raise_payout(client, users, amount) -> dict:
    # Raised by another Finance Manager, so every standard signer may sign (maker-checker).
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


def sign_in_order(client, users, approval_id, signers):
    body = None
    for name in signers:
        res = decide(client, users[name], approval_id)
        assert res.status_code == 200, res.text
        body = res.json()
    return body


# ---------- the table ----------


@pytest.mark.parametrize(
    ("amount", "stages"),
    [
        (Decimal("1"), (STAGE_OM,)),
        (Decimal("100000"), (STAGE_OM,)),
        (Decimal("100000.01"), (STAGE_OM, STAGE_CM)),
        (Decimal("1000000"), (STAGE_OM, STAGE_CM)),
        (Decimal("1000000.01"), (STAGE_OM, STAGE_CM, STAGE_HEAD_OF_FINANCE)),
        (Decimal("5000000"), (STAGE_OM, STAGE_CM, STAGE_HEAD_OF_FINANCE)),
        (Decimal("5000000.01"), (STAGE_OM, STAGE_CM, STAGE_HEAD_OF_FINANCE, STAGE_CFO)),
        (Decimal("10000000"), (STAGE_OM, STAGE_CM, STAGE_HEAD_OF_FINANCE, STAGE_CFO)),
        (Decimal("10000000.01"), (STAGE_OM, STAGE_CM, STAGE_HEAD_OF_FINANCE, STAGE_CFO, STAGE_CEO)),
    ],
)
def test_stages_follow_the_approval_table(amount, stages):
    assert required_stages(amount) == stages


@pytest.mark.parametrize(
    ("amount", "stages"),
    [
        (Decimal("999999.99"), (STAGE_HEAD_OF_FINANCE, STAGE_CFO)),
        (Decimal("1000000"), (STAGE_HEAD_OF_FINANCE, STAGE_CFO, STAGE_CEO)),
    ],
)
def test_the_old_chain_is_kept_for_payouts_already_on_it(amount, stages):
    assert required_stages(amount, SCHEME_OLD_CHAIN) == stages


# ---------- walking the table ----------


def test_up_to_one_lakh_the_om_alone_approves(client, users):
    p = raise_payout(client, users, ONE_LAKH)
    body = submit(client, users, p["id"]).json()
    assert body["status"] == "Submitted for OM Approval"
    assert stage_view(body) == [("OM", "waiting", None)]
    for other in ("compliance", "manager", "cfo", "ceo"):
        assert decide(client, users[other], p["id"]).status_code == 403
    body = decide(client, users["coordinator"], p["id"]).json()
    assert body["status"] == "Payment Ready"


def test_above_one_lakh_the_cm_is_final(client, users):
    p = raise_payout(client, users, TEN_LAKH)
    body = submit(client, users, p["id"]).json()
    assert [s["label"] for s in body["stages"]] == ["OM", "CM"]
    body = decide(client, users["coordinator"], p["id"]).json()
    assert body["status"] == "Submitted for CM Approval"
    assert decide(client, users["manager"], p["id"]).status_code == 403
    assert decide(client, users["compliance"], p["id"]).json()["status"] == "Payment Ready"


def test_above_ten_lakh_the_head_of_finance_is_final(client, users):
    p = raise_payout(client, users, FIFTY_LAKH)
    body = submit(client, users, p["id"]).json()
    assert [s["label"] for s in body["stages"]] == ["OM", "CM", "Head of Finance"]
    body = sign_in_order(client, users, p["id"], ["coordinator", "compliance", "manager"])
    assert body["status"] == "Payment Ready"


def test_above_fifty_lakh_the_cfo_is_final(client, users):
    p = raise_payout(client, users, ONE_CRORE)
    body = submit(client, users, p["id"]).json()
    assert [s["label"] for s in body["stages"]] == ["OM", "CM", "Head of Finance", "CFO"]
    assert sign_in_order(client, users, p["id"], ["coordinator", "compliance", "manager", "cfo"])["status"] == \
        "Payment Ready"


def test_above_one_crore_admin_is_the_final_approver(client, users):
    p = raise_payout(client, users, ONE_CRORE + 1)
    body = submit(client, users, p["id"]).json()
    assert [s["label"] for s in body["stages"]] == ["OM", "CM", "Head of Finance", "CFO", "Admin"]
    assert [s["role"] for s in body["stages"]] == [
        "COORDINATOR", "COMPLIANCE_MANAGER", "FINANCE_MANAGER", "CFO", "ADMIN_CEO",
    ]

    # Out of order: refused.
    assert decide(client, users["ceo"], p["id"]).status_code == 403
    body = sign_in_order(client, users, p["id"], ["coordinator", "compliance", "manager", "cfo"])
    assert body["status"] == "Submitted for CEO Approval"
    assert stage_view(body)[4] == ("Admin", "waiting", None)

    body = decide(client, users["ceo"], p["id"]).json()
    assert body["status"] == "Payment Ready"
    assert [s["state"] for s in body["stages"]] == ["done"] * 5
    decisions = [a["decision"] for a in body["actions"]]
    assert decisions == [
        "Submitted for OM Approval", "OM Approved", "CM Approved", "Head of Finance Approved", "CFO Approved",
        "Admin Approved", "Payment Ready",
    ]


def test_the_ceo_route_does_not_skip_the_stages(client, users):
    p = raise_payout(client, users, ONE_CRORE + 1)
    submit(client, users, p["id"])
    res = client.post(f"/api/approvals/{p['id']}/ceo", json={"approve": True}, headers=auth_header(users["ceo"]))
    assert res.status_code == 403
    assert client.get(f"/api/approvals/{p['id']}", headers=auth_header(users["ceo"])).json()["status"] == \
        "Submitted for OM Approval"


def test_om_and_cm_can_open_approvals_but_not_raise_payouts(client, users):
    p = raise_payout(client, users, TEN_LAKH)
    submit(client, users, p["id"])
    for name in ("coordinator", "compliance"):
        h = auth_header(users[name])
        assert client.get("/api/approvals", headers=h).status_code == 200
        assert client.get(f"/api/approvals/{p['id']}", headers=h).status_code == 200
        assert client.post("/api/approvals", json={"payee_name": "X", "amount": 1}, headers=h).status_code == 403
    assert client.get("/api/approvals", headers=auth_header(users["exec"])).status_code == 403


# ---------- maker-checker ----------


def test_whoever_raised_a_payout_can_sign_no_stage_of_it(client, users, db):
    res = client.post("/api/approvals", json={"payee_name": "Quanta Labs", "amount": FIFTY_LAKH},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 201, res.text
    p = res.json()
    submit(client, users, p["id"])
    assert res.json()["requested_by_id"] == users["manager"].id
    sign_in_order(client, users, p["id"], ["coordinator", "compliance"])

    res = decide(client, users["manager"], p["id"])
    assert res.status_code == 403
    assert "maker-checker" in res.json()["detail"] and "raised this payout" in res.json()["detail"]
    res = decide(client, users["manager"], p["id"], approve=False, comment="Wrong bank")
    assert res.status_code == 403
    assert db.get(PaymentApproval, p["id"]).status == ApprovalStatus.SUBMITTED_HOF

    # Another Head of Finance signs it.
    other = _make_user(db, "manager3@optiminastic.com", UserRole.FINANCE_MANAGER)
    assert decide(client, other, p["id"]).json()["status"] == "Payment Ready"


# ---------- one person, one stage ----------


def test_one_person_cannot_approve_two_stages(client, users, db):
    p = raise_payout(client, users, TEN_LAKH)
    submit(client, users, p["id"])
    assert decide(client, users["coordinator"], p["id"]).status_code == 200

    # The OM becomes the CM mid-flow: still cannot sign the next stage.
    coordinator = db.merge(users["coordinator"])
    coordinator.role = UserRole.COMPLIANCE_MANAGER
    db.commit()
    res = decide(client, coordinator, p["id"])
    assert res.status_code == 400
    assert "already approved" in res.json()["detail"]


def test_a_stage_cannot_be_signed_twice_in_the_database(db, users):
    approval = PaymentApproval(payee_name="Quanta", amount=10, net_payable=10, approval_round=1)
    db.add(approval)
    db.flush()
    for user in (users["coordinator"], users["exec"]):
        db.add(PayoutStageApproval(approval_id=approval.id, round=1, stage=STAGE_OM, user_id=user.id,
                                   approver_name=user.name, approver_role=user.role.value))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_one_person_cannot_hold_two_stages_in_the_database(db, users):
    approval = PaymentApproval(payee_name="Quanta", amount=10, net_payable=10, approval_round=1)
    db.add(approval)
    db.flush()
    coordinator = users["coordinator"]
    for stage in (STAGE_OM, STAGE_CM):
        db.add(PayoutStageApproval(approval_id=approval.id, round=1, stage=stage, user_id=coordinator.id,
                                   approver_name=coordinator.name, approver_role=coordinator.role.value))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


# ---------- records ----------


def test_each_stage_is_recorded_insert_only_and_audited(client, users, db):
    p = raise_payout(client, users, ONE_CRORE + 1)
    approve_all_stages(client, users, p["id"])

    rows = db.query(PayoutStageApproval).filter_by(approval_id=p["id"]).order_by(PayoutStageApproval.id).all()
    assert [(r.stage, r.user_id, r.round) for r in rows] == [
        (STAGE_OM, users["coordinator"].id, 1), (STAGE_CM, users["compliance"].id, 1),
        (STAGE_HEAD_OF_FINANCE, users["manager"].id, 1), (STAGE_CFO, users["cfo"].id, 1),
        (STAGE_CEO, users["ceo"].id, 1),
    ]
    assert all(r.created_at for r in rows)

    actions = [a.action for a in db.query(AuditLog).filter_by(entity_type="PaymentApproval", entity_id=p["id"])]
    for label in ("OM", "CM", "Head of Finance", "CFO", "Admin"):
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


def test_om_rejection_needs_a_reason_and_can_be_resubmitted(client, users):
    p = raise_payout(client, users, TEN_LAKH)
    submit(client, users, p["id"])
    assert decide(client, users["coordinator"], p["id"], approve=False).status_code == 422

    body = decide(client, users["coordinator"], p["id"], approve=False, comment="Wrong bank").json()
    assert body["status"] == "OM Rejected"
    assert body["actions"][-1]["decision"] == "OM Rejected"
    assert body["actions"][-1]["comments"] == "Wrong bank"

    # Resubmitted, it starts again at the OM: the same people can sign afresh.
    body = submit(client, users, p["id"]).json()
    assert body["status"] == "Submitted for OM Approval"
    assert stage_view(body) == [("OM", "waiting", None), ("CM", "pending", None)]
    assert sign_in_order(client, users, p["id"], ["coordinator", "compliance"])["status"] == "Payment Ready"


def test_a_later_rejection_starts_the_new_round_over(client, users):
    p = raise_payout(client, users, ONE_CRORE + 1)
    submit(client, users, p["id"])
    sign_in_order(client, users, p["id"], ["coordinator", "compliance", "manager"])
    body = decide(client, users["cfo"], p["id"], approve=False, comment="Hold for now").json()
    assert body["status"] == "CFO Rejected"
    assert body["cfo_comment"] == "Hold for now"

    body = submit(client, users, p["id"]).json()
    assert [s["state"] for s in body["stages"]] == ["waiting", "pending", "pending", "pending", "pending"]
    assert sign_in_order(client, users, p["id"], ALL_SIGNERS)["status"] == "Payment Ready"


def test_admin_rejection_sends_it_back(client, users):
    p = raise_payout(client, users, ONE_CRORE + 1)
    submit(client, users, p["id"])
    sign_in_order(client, users, p["id"], ["coordinator", "compliance", "manager", "cfo"])
    body = decide(client, users["ceo"], p["id"], approve=False, comment="Too high").json()
    assert body["status"] == "CEO Rejected"
    assert body["ceo_comment"] == "Too high"
    assert submit(client, users, p["id"]).json()["status"] == "Submitted for OM Approval"


# ---------- payouts already in flight finish on the old chain ----------


def make_old_chain_payout(db, amount, status=ApprovalStatus.SUBMITTED_HOF) -> int:
    """A payout submitted before the approval table: round 1 of the old Head of Finance > CFO (> CEO) chain."""
    approval = PaymentApproval(payee_name="Old Payee", amount=amount, net_payable=amount, status=status,
                               approval_round=1, approval_scheme=SCHEME_OLD_CHAIN)
    db.add(approval)
    db.commit()
    return approval.id


def test_a_payout_in_flight_finishes_on_the_old_chain(client, users, db):
    approval_id = make_old_chain_payout(db, TEN_LAKH)
    body = client.get(f"/api/approvals/{approval_id}", headers=auth_header(users["ceo"])).json()
    assert [s["label"] for s in body["stages"]] == ["Head of Finance", "CFO", "Admin"]
    assert decide(client, users["coordinator"], approval_id).status_code == 403
    assert sign_in_order(client, users, approval_id, ["manager", "cfo", "ceo"])["status"] == "Payment Ready"


def test_an_old_chain_payout_keeps_its_own_maker_checker_rule(client, users, db):
    """On the old chain only the Head of Finance stage was barred to the raiser, so a CFO who raised
    a payout still signs its CFO stage, and it does not get stuck."""
    approval_id = make_old_chain_payout(db, ONE_LAKH, status=ApprovalStatus.SUBMITTED_CFO)
    row = db.get(PaymentApproval, approval_id)
    row.requested_by_id = users["cfo"].id
    db.add(PayoutStageApproval(approval_id=approval_id, round=1, stage=STAGE_HEAD_OF_FINANCE,
                               user_id=users["manager"].id, approver_name="Manager", approver_role="FINANCE_MANAGER"))
    db.commit()
    assert decide(client, users["cfo"], approval_id).json()["status"] == "Payment Ready"


def test_a_draft_previews_the_current_table(client, users, db):
    approval_id = make_old_chain_payout(db, TEN_LAKH, status=ApprovalStatus.DRAFT)
    row = db.get(PaymentApproval, approval_id)
    row.approval_round = 0
    db.commit()
    body = client.get(f"/api/approvals/{approval_id}", headers=auth_header(users["ceo"])).json()
    assert [s["label"] for s in body["stages"]] == ["OM", "CM"]


def test_an_old_chain_payout_resubmitted_after_rejection_uses_the_table(client, users, db):
    approval_id = make_old_chain_payout(db, ONE_LAKH)
    decide(client, users["manager"], approval_id, approve=False, comment="Redo")
    body = submit(client, users, approval_id).json()
    assert body["status"] == "Submitted for OM Approval"
    assert [s["label"] for s in body["stages"]] == ["OM"]


def make_legacy_waiting_for_ceo(db, amount) -> int:
    """A payout submitted under the old single sign-off: status Submitted for CEO, round 0, no stages."""
    approval = PaymentApproval(payee_name="Old Payee", amount=amount, net_payable=amount,
                               status=ApprovalStatus.SUBMITTED_CEO)
    db.add(approval)
    db.commit()
    return approval.id


@pytest.mark.parametrize("amount", [ONE_LAKH, ONE_CRORE + 1])
def test_a_payout_already_waiting_for_the_ceo_is_approved_by_the_ceo_alone(client, users, db, amount):
    approval_id = make_legacy_waiting_for_ceo(db, amount)
    body = client.get(f"/api/approvals/{approval_id}", headers=auth_header(users["ceo"])).json()
    assert stage_view(body) == [("Admin", "waiting", None)]

    assert decide(client, users["manager"], approval_id).status_code == 403
    assert decide(client, users["coordinator"], approval_id).status_code == 403
    body = decide(client, users["ceo"], approval_id).json()
    assert body["status"] == "Payment Ready"
    assert stage_view(body) == [("Admin", "done", "Ceo")]


def test_a_legacy_payout_still_works_through_the_ceo_route(client, users, db):
    approval_id = make_legacy_waiting_for_ceo(db, ONE_LAKH)
    res = client.post(f"/api/approvals/{approval_id}/ceo", json={"approve": True}, headers=auth_header(users["ceo"]))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "Payment Ready"


# ---------- release: the bank reference is optional ----------


def test_release_without_a_bank_reference(client, users):
    p = raise_payout(client, users, ONE_LAKH)
    approve_all_stages(client, users, p["id"])
    res = client.post(f"/api/approvals/{p['id']}/release", json={}, headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "Payment Released"
    assert body["payment_reference"] is None
    assert body["actions"][-1]["decision"] == "Payment Released"


def test_release_still_keeps_a_bank_reference_when_given(client, users):
    p = raise_payout(client, users, ONE_LAKH)
    approve_all_stages(client, users, p["id"])
    res = client.post(f"/api/approvals/{p['id']}/release", json={"payment_reference": "utr 123456"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    assert res.json()["payment_reference"] == "UTR123456"


def test_a_payout_cannot_be_released_before_its_last_stage(client, users):
    p = raise_payout(client, users, ONE_CRORE + 1)
    submit(client, users, p["id"])
    sign_in_order(client, users, p["id"], ["coordinator", "compliance", "manager", "cfo"])
    res = client.post(f"/api/approvals/{p['id']}/release", json={}, headers=auth_header(users["manager"]))
    assert res.status_code == 400


# ---------- what is waiting ----------


def test_payouts_in_any_stage_count_as_pending_on_the_dashboard(client, users):
    first = raise_payout(client, users, TEN_LAKH)
    submit(client, users, first["id"])
    second = raise_payout(client, users, TEN_LAKH)
    submit(client, users, second["id"])
    decide(client, users["coordinator"], second["id"])
    # A Finance Executive signs no stage, so their queue lists every pending payout.
    summary = client.get("/api/dashboard/summary", headers=auth_header(users["exec"])).json()
    assert summary["pending_approvals"] == 2
    assert {a["status"] for a in summary["approvals_queue"]} == {
        "Submitted for OM Approval", "Submitted for CM Approval",
    }


def test_the_list_shows_each_payouts_stages(client, users):
    p = raise_payout(client, users, FIFTY_LAKH)
    submit(client, users, p["id"])
    listed = client.get("/api/approvals", headers=auth_header(users["manager"])).json()
    assert [s["role"] for s in listed[0]["stages"]] == ["COORDINATOR", "COMPLIANCE_MANAGER", "FINANCE_MANAGER"]
