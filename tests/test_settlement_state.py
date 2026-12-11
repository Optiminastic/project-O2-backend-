import pytest

from app.models import SettlementSnapshot
from tests.conftest import auth_header
from tests.settlement_fixtures import assigned_vendor, full_flow_project, plain_project


@pytest.fixture
def cleared(client, users):
    res = client.post("/api/compliance/cash-settlement/enable",
                      files={"letter": ("clearance.pdf", b"%PDF-1.4 letter", "application/pdf")},
                      headers=auth_header(users["ceo"]))
    assert res.status_code == 200, res.text


def _post(client, user, project_id, action, body=None):
    return client.post(f"/api/projects/{project_id}/settlement/{action}", json=body or {}, headers=auth_header(user))


def test_settlement_view_shows_flowchart_values(client, users, db, client_row):
    project_id = full_flow_project(client, users, db, client_row)
    res = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["coordinator"]))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "Draft" and body["cleared"] is False
    keyed = {(s["key"], s["party"]): s for s in body["settlement"]["steps"]}
    assert keyed[("paid_to_vendor", "Flow Vendor 0")]["expected"] == "114.84"


def test_finalize_refused_until_ca_clearance(client, users, db, client_row):
    project_id = full_flow_project(client, users, db, client_row)
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 200
    res = _post(client, users["ceo"], project_id, "finalize")
    assert res.status_code == 400 and "CA" in res.json()["detail"]


def test_full_cycle_keeps_every_version(client, users, db, client_row, cleared):
    project_id = full_flow_project(client, users, db, client_row)
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 200
    assert _post(client, users["cfo"], project_id, "finalize").status_code == 200
    assert _post(client, users["ceo"], project_id, "reopen", {"reason": "Bank charge found"}).status_code == 200
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 200
    assert _post(client, users["ceo"], project_id, "finalize").status_code == 200
    versions = client.get(f"/api/projects/{project_id}/settlement/versions", headers=auth_header(users["exec"])).json()
    assert [v["version"] for v in versions["snapshots"]] == [1, 2]
    for n in (1, 2):
        one = client.get(f"/api/projects/{project_id}/settlement/versions/{n}", headers=auth_header(users["exec"])).json()
        assert one["hash_valid"] is True
    assert [e["to_status"] for e in versions["events"]] == ["Reconciled", "Finalized", "Draft", "Reconciled", "Finalized"]


def test_roles(client, users, db, client_row, cleared):
    project_id = full_flow_project(client, users, db, client_row)
    assert _post(client, users["ceo"], project_id, "reconcile").status_code == 403
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 200
    assert _post(client, users["manager"], project_id, "finalize").status_code == 403
    assert _post(client, users["cfo"], project_id, "finalize").status_code == 200
    assert _post(client, users["cfo"], project_id, "reopen", {"reason": "x"}).status_code == 403


def test_reopen_and_unreconcile_need_a_reason(client, users, db, client_row, cleared):
    project_id = full_flow_project(client, users, db, client_row)
    _post(client, users["manager"], project_id, "reconcile")
    assert _post(client, users["manager"], project_id, "unreconcile", {"reason": ""}).status_code == 422


def test_unverified_slip_blocks_finalize(client, users, db, client_row, cleared):
    project_id = full_flow_project(client, users, db, client_row, verify_slip=False)
    _post(client, users["manager"], project_id, "reconcile")
    res = _post(client, users["ceo"], project_id, "finalize")
    assert res.status_code == 400 and "slip" in res.json()["detail"]


def test_a_rate_change_after_finalize_leaves_the_snapshot(client, users, db, client_row, cleared):
    from app.models import Vendor
    project_id = full_flow_project(client, users, db, client_row)
    _post(client, users["manager"], project_id, "reconcile")
    _post(client, users["cfo"], project_id, "finalize")
    before = db.query(SettlementSnapshot).filter_by(project_id=project_id).one().snapshot
    vendor = db.query(Vendor).filter(Vendor.bill_share_rate.is_not(None)).first()
    vendor.cash_return_fee_rate = 2
    db.commit()
    db.expire_all()
    assert db.query(SettlementSnapshot).filter_by(project_id=project_id).one().snapshot == before
    body = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()
    assert body["changed_since_finalized"]  # live figures now differ


def test_cash_changes_refused_while_finalized(client, users, db, client_row, cleared):
    project_id = full_flow_project(client, users, db, client_row)
    _post(client, users["manager"], project_id, "reconcile")
    _post(client, users["cfo"], project_id, "finalize")
    handovers = client.get(f"/api/projects/{project_id}/handovers", headers=auth_header(users["exec"])).json()
    res = client.post(f"/api/projects/{project_id}/handovers/{handovers[0]['id']}/void", json={"reason": "x"},
                      headers=auth_header(users["manager"]))
    assert res.status_code == 409


def test_slip_verification_refused_while_finalized(client, users, db, client_row, cleared):
    from app.models import AgentCashHandover
    project_id = full_flow_project(client, users, db, client_row)
    _post(client, users["manager"], project_id, "reconcile")
    assert _post(client, users["cfo"], project_id, "finalize").status_code == 200
    handover = db.query(AgentCashHandover).filter_by(project_id=project_id).one()
    handover.slip_verified_at = None  # a slip left unverified, as if the check had been missed
    handover.slip_verified_by_id = None
    db.commit()
    res = client.post(f"/api/projects/{project_id}/handovers/{handover.id}/verify", headers=auth_header(users["cfo"]))
    assert res.status_code == 409
    db.expire_all()
    assert db.get(AgentCashHandover, handover.id).slip_verified_at is None


def test_two_finalizations_race_to_one(client, users, db, client_row, cleared):
    from app.services.locks import lock_projects
    from tests.settlement_fixtures import run_while_locked
    project_id = full_flow_project(client, users, db, client_row)
    _post(client, users["manager"], project_id, "reconcile")

    def meanwhile(holder):
        from app.models import User
        from app.services import settlement_state
        settlement_state.finalize(holder, project_id, holder.get(User, users["ceo"].id), lock=False)

    res = run_while_locked(lambda h: lock_projects(h, [project_id]),
                           lambda: _post(client, users["cfo"], project_id, "finalize"), meanwhile)
    assert res.status_code == 409
    assert db.query(SettlementSnapshot).filter_by(project_id=project_id).count() == 1


def test_turning_the_gate_off_blocks_finalize_and_keeps_snapshots(client, users, db, client_row, cleared):
    project_id = full_flow_project(client, users, db, client_row)
    _post(client, users["manager"], project_id, "reconcile")
    _post(client, users["cfo"], project_id, "finalize")
    before = db.query(SettlementSnapshot).filter_by(project_id=project_id).one()
    assert client.post("/api/compliance/cash-settlement/disable", json={"reason": "CA withdrew clearance"},
                       headers=auth_header(users["ceo"])).status_code == 200
    _post(client, users["ceo"], project_id, "reopen", {"reason": "Recheck"})
    _post(client, users["manager"], project_id, "reconcile")
    res = _post(client, users["ceo"], project_id, "finalize")
    assert res.status_code == 400 and "CA" in res.json()["detail"]
    db.expire_all()
    again = db.query(SettlementSnapshot).filter_by(project_id=project_id).one()
    assert (again.id, again.content_hash, again.snapshot) == (before.id, before.content_hash, before.snapshot)


def test_gate_off_and_finalize_race(client, users, db, client_row, cleared):
    """Hold the gate row FOR UPDATE (as turning it off does); finalize must wait, then see it off."""
    from app.models import ComplianceGate
    from tests.settlement_fixtures import run_while_locked
    project_id = full_flow_project(client, users, db, client_row)
    _post(client, users["manager"], project_id, "reconcile")

    def lock(holder):
        holder.query(ComplianceGate).filter_by(key="cash_settlement").with_for_update().one()

    def meanwhile(holder):
        holder.query(ComplianceGate).filter_by(key="cash_settlement").one().enabled = False

    res = run_while_locked(lock, lambda: _post(client, users["cfo"], project_id, "finalize"), meanwhile)
    assert res.status_code == 400
    assert db.query(SettlementSnapshot).filter_by(project_id=project_id).count() == 0


def test_a_payout_moving_to_verified_does_not_change_the_settlement(client, users, db, client_row):
    from app.models import ApprovalStatus, PaymentApproval
    project_id = full_flow_project(client, users, db, client_row)
    first = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    for approval in db.query(PaymentApproval).filter_by(status=ApprovalStatus.PAYMENT_RELEASED):
        approval.status = ApprovalStatus.PAYMENT_VERIFIED
    db.commit()
    second = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    assert first == second


def test_non_participating_vendor_on_the_project_leaves_the_flowchart_figures(client, users, db, client_row):
    from tests.settlement_fixtures import code_for, plain_vendor, release_payout
    project_id = full_flow_project(client, users, db, client_row)
    other = plain_vendor(db, n=77)
    code = code_for(other, client_row, agreed_cost=500)
    release_payout(db, other, code, 300)
    body = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()
    keyed = {(s["key"], s["party"]): s for s in body["settlement"]["steps"]}
    assert keyed[("paid_to_vendor", "Flow Vendor 0")]["expected"] == "114.84"
    assert not [k for k in keyed if k[1] == "Plain Vendor 77"]
    assert body["settlement"]["reconciliation"]["paid_to_other_vendors"] == "300.00"


def test_mismatched_bill_blocks_only_a_participating_project(client, users, db, client_row):
    from tests.settlement_fixtures import bill_with_lines, plain_vendor, code_for
    project_id = full_flow_project(client, users, db, client_row)
    other_project = plain_project(db, client_row)
    v = plain_vendor(db, n=5)
    bill_with_lines(db, v, [(code_for(v, client_row, project_id=project_id), 60.0),
                            (code_for(v, client_row, project_id=other_project), 30.0)], taxable=100.0)
    flow = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    plain = client.get(f"/api/projects/{other_project}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    assert any("difference ₹10.00" in b for b in flow["blockers"])
    assert not plain["blockers"] and any("difference ₹10.00" in n for n in plain["information"])


def test_lineless_bill_records_the_single_project_bill_source(client, users, db, client_row):
    from tests.settlement_fixtures import lineless_bill
    project_id = full_flow_project(client, users, db, client_row)
    bill_id = lineless_bill(db, assigned_vendor(db, project_id, n=6), project_id, taxable=100.0, gst=18.0, tds=2.0)
    s = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    row = next(r for r in s["bill_allocations"] if r["bill_id"] == bill_id)
    assert (row["source"], row["tds"], row["problem"]) == ("single_project_bill", "2.00", None)


def test_bill_allocations_go_into_the_snapshot_unchanged(client, users, db, client_row, cleared):
    project_id = full_flow_project(client, users, db, client_row)
    live = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    assert [(r["source"], r["tds"], r["problem"]) for r in live["bill_allocations"]] == [("bill_line_allocation", "1.98", None)]
    _post(client, users["manager"], project_id, "reconcile")
    _post(client, users["cfo"], project_id, "finalize")
    one = client.get(f"/api/projects/{project_id}/settlement/versions/1", headers=auth_header(users["exec"])).json()
    assert one["settlement"]["bill_allocations"] == live["bill_allocations"]
    assert one["finalized_by_name"] == users["cfo"].name and one["hash_valid"] is True
    snap = db.query(SettlementSnapshot).filter_by(project_id=project_id).one()
    assert snap.snapshot["settlement"]["bill_allocations"] == live["bill_allocations"]


def _paid_payout(db, vendor, bill_id, amount, line_id=None):
    from app.models import ApprovalStatus, PaymentApproval, PayoutAllocation
    approval = PaymentApproval(payee_name=vendor.business_name, amount=amount, vendor_id=vendor.id,
                               vendor_invoice_id=bill_id, status=ApprovalStatus.PAYMENT_RELEASED)
    db.add(approval)
    db.flush()
    db.add(PayoutAllocation(approval_id=approval.id, vendor_invoice_id=bill_id, line_id=line_id, amount=amount))
    db.commit()
    return approval.id


UNLINKED = "Payout #{} is not tied to a bill line; Finance must reconcile it."


def test_an_unlinked_paid_payout_blocks_only_a_participating_project(client, users, db, client_row):
    from tests.settlement_fixtures import bill_with_lines, code_for, plain_vendor
    project_id = full_flow_project(client, users, db, client_row)
    other_project = plain_project(db, client_row)
    ids = []
    for pid, n in ((project_id, 8), (other_project, 9)):
        v = plain_vendor(db, n=n)
        bill_id = bill_with_lines(db, v, [(code_for(v, client_row, project_id=pid), 50.0)], taxable=50.0, gst=9.0, tds=1.0)
        ids.append(_paid_payout(db, v, bill_id, 50))  # the bill has a line, the payout is not tied to it
    flow = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    plain = client.get(f"/api/projects/{other_project}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    assert UNLINKED.format(ids[0]) in flow["blockers"]
    assert not plain["blockers"] and UNLINKED.format(ids[1]) in plain["information"]
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 400


def test_a_payout_partly_off_the_bill_lines_is_unlinked(client, users, db, client_row):
    from app.models import ApprovalStatus, PaymentApproval, PayoutAllocation, VendorInvoice
    from tests.settlement_fixtures import bill_with_lines, code_for, plain_vendor
    project_id = full_flow_project(client, users, db, client_row)
    v = plain_vendor(db, n=10)
    bill_id = bill_with_lines(db, v, [(code_for(v, client_row, project_id=project_id), 50.0)], taxable=50.0)
    line_id = db.get(VendorInvoice, bill_id).lines[0].id
    approval = PaymentApproval(payee_name=v.business_name, amount=50, vendor_id=v.id, vendor_invoice_id=bill_id,
                               status=ApprovalStatus.PAYMENT_RELEASED)
    db.add(approval)
    db.flush()
    db.add_all([PayoutAllocation(approval_id=approval.id, vendor_invoice_id=bill_id, line_id=line_id, amount=30),
                PayoutAllocation(approval_id=approval.id, vendor_invoice_id=bill_id, line_id=None, amount=20)])
    tied = _paid_payout(db, v, bill_id, 10, line_id=line_id)
    flow = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    assert UNLINKED.format(approval.id) in flow["blockers"]
    assert UNLINKED.format(tied) not in flow["blockers"]


def test_a_payout_on_a_valid_single_project_bill_is_tied_to_the_project(client, users, db, client_row, cleared):
    from app.models import ApprovalStatus, PaymentApproval
    from tests.settlement_fixtures import lineless_bill
    project_id = full_flow_project(client, users, db, client_row)
    v = assigned_vendor(db, project_id, n=11)
    bill_id = lineless_bill(db, v, project_id, taxable=50.0, gst=9.0, tds=1.0)
    with_allocation = _paid_payout(db, v, bill_id, 30)
    without = PaymentApproval(payee_name=v.business_name, amount=20, vendor_id=v.id, vendor_invoice_id=bill_id,
                              status=ApprovalStatus.PAYMENT_RELEASED)
    db.add(without)
    db.commit()
    s = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    assert not s["blockers"] and not s["information"]
    assert UNLINKED.format(with_allocation) not in s["blockers"] + s["information"]
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 200
    assert _post(client, users["cfo"], project_id, "finalize").status_code == 200


def test_a_payout_on_a_problem_bill_is_unlinked(client, users, db, client_row):
    from tests.settlement_fixtures import lineless_bill, plain_vendor
    project_id = full_flow_project(client, users, db, client_row)
    v = plain_vendor(db, n=12)  # not assigned to the project, so the lineless bill has no valid project
    bill_id = lineless_bill(db, v, project_id, taxable=50.0, gst=9.0, tds=1.0)
    approval_id = _paid_payout(db, v, bill_id, 50)
    s = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    assert UNLINKED.format(approval_id) in s["blockers"]


def test_optiminastic_commission_follows_the_taxable_share_and_skips_problem_bills(client, users, db, client_row):
    from app.models import VendorInvoice
    from tests.settlement_fixtures import bill_with_lines, code_for, plain_vendor
    project_id = full_flow_project(client, users, db, client_row)
    other_project = plain_project(db, client_row)
    v = plain_vendor(db, n=13)
    here, there = code_for(v, client_row, project_id=project_id), code_for(v, client_row, project_id=other_project)
    split = bill_with_lines(db, v, [(here, 60.0), (there, 40.0)], taxable=100.0)
    mismatched = bill_with_lines(db, v, [(there, 30.0)], taxable=100.0)
    db.get(VendorInvoice, split).commission_amount = 3.33
    db.get(VendorInvoice, mismatched).commission_amount = 5.0
    db.commit()

    def commission(pid):
        s = client.get(f"/api/projects/{pid}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
        return s["reconciliation"]["optiminastic_commission_on_payouts"]

    # 333 paise split 60/40: 199.8 and 133.2, the leftover paisa to the larger remainder.
    assert (commission(project_id), commission(other_project)) == ("2.00", "1.33")


def test_a_short_step_needs_a_note_keyed_by_step_and_party(client, users, db, client_row):
    from app.models import Payment
    project_id = full_flow_project(client, users, db, client_row)
    payment = db.query(Payment).one()
    payment.amount = 115.0
    db.commit()
    res = _post(client, users["manager"], project_id, "reconcile")
    assert res.status_code == 400 and "Bank receipt" in res.json()["detail"]
    notes = {"bank_receipt:": "Client short-paid by one rupee"}
    res = _post(client, users["manager"], project_id, "reconcile", {"notes": notes})
    assert res.status_code == 400 and "Paid to vendor (Flow Vendor 0)" in res.json()["detail"]
    notes["paid_to_vendor:Flow Vendor 0"] = "Paid on the invoice before the short payment"
    res = _post(client, users["manager"], project_id, "reconcile", {"notes": notes})
    assert res.status_code == 200, res.text
    versions = client.get(f"/api/projects/{project_id}/settlement/versions", headers=auth_header(users["exec"])).json()
    assert "Client short-paid" in versions["events"][-1]["reason"]


def test_a_difference_after_reconcile_blocks_finalize(client, users, db, client_row, cleared):
    from app.models import Payment
    project_id = full_flow_project(client, users, db, client_row)
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 200
    payment = db.query(Payment).one()
    payment.amount = 115.0
    db.commit()
    res = _post(client, users["cfo"], project_id, "finalize")
    assert res.status_code == 400
    assert res.json()["detail"].startswith("A difference appeared after Reconcile with no note: Bank receipt")
    assert db.query(SettlementSnapshot).filter_by(project_id=project_id).count() == 0


def test_a_difference_noted_at_reconcile_still_finalizes(client, users, db, client_row, cleared):
    from app.models import Payment
    project_id = full_flow_project(client, users, db, client_row)
    payment = db.query(Payment).one()
    payment.amount = 115.0
    db.commit()
    notes = {"bank_receipt:": "Client short-paid by one rupee", "paid_to_vendor:Flow Vendor 0": "Paid before"}
    assert _post(client, users["manager"], project_id, "reconcile", {"notes": notes}).status_code == 200
    assert _post(client, users["cfo"], project_id, "finalize").status_code == 200


def test_reconcile_notes_must_name_a_step_and_stay_short(client, users, db, client_row):
    project_id = full_flow_project(client, users, db, client_row)
    for notes in ({"bank_receipt": "no colon"}, {"made_up:": "unknown step"}, {"bank_receipt:": "x" * 2001}):
        res = _post(client, users["manager"], project_id, "reconcile", {"notes": notes})
        assert res.status_code == 422, notes
    ok = {"bank_receipt:": "x" * 2000, "paid_to_vendor:Flow Vendor 0": "fine"}
    assert _post(client, users["manager"], project_id, "reconcile", {"notes": ok}).status_code == 200


def test_reopen_needs_a_reason(client, users, db, client_row, cleared):
    project_id = full_flow_project(client, users, db, client_row)
    _post(client, users["manager"], project_id, "reconcile")
    assert _post(client, users["cfo"], project_id, "finalize").status_code == 200
    assert _post(client, users["ceo"], project_id, "reopen", {"reason": "   "}).status_code == 422
    assert _post(client, users["ceo"], project_id, "reopen", {}).status_code == 422


def test_unknown_project_is_404(client, users):
    assert client.get("/api/projects/99999/settlement", headers=auth_header(users["exec"])).status_code == 404


def test_a_lineless_bill_payout_to_a_vendor_outside_the_flow_counts_as_paid_to_other_vendors(client, users, db, client_row):
    from app.models import ApprovalStatus, PaymentApproval
    from tests.settlement_fixtures import lineless_bill
    project_id = full_flow_project(client, users, db, client_row)
    v = assigned_vendor(db, project_id, n=20)
    bill_id = lineless_bill(db, v, project_id, taxable=50.0, gst=9.0, tds=1.0)
    _paid_payout(db, v, bill_id, 30)
    db.add(PaymentApproval(payee_name=v.business_name, amount=20, vendor_id=v.id, vendor_invoice_id=bill_id,
                           status=ApprovalStatus.PAYMENT_RELEASED))
    db.add(PaymentApproval(payee_name=v.business_name, amount=7, vendor_id=v.id, vendor_invoice_id=bill_id,
                           status=ApprovalStatus.PAYMENT_READY))
    db.commit()
    s = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    assert s["reconciliation"]["paid_to_other_vendors"] == "50.00"
    assert s["reconciliation"]["bank_retained"] == "-48.84"  # 116 - 114.84 - 50
    assert not s["blockers"]


def test_a_lineless_bill_payout_to_a_participating_vendor_is_unlinked(client, users, db, client_row):
    from app.models import Vendor
    from tests.settlement_fixtures import lineless_bill
    project_id = full_flow_project(client, users, db, client_row)
    v = db.query(Vendor).filter_by(business_name="Flow Vendor 0").one()
    bill_id = lineless_bill(db, v, project_id, taxable=40.0, gst=7.2, tds=0.4)
    approval_id = _paid_payout(db, v, bill_id, 40)
    s = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    assert UNLINKED.format(approval_id) in s["blockers"]
    assert s["reconciliation"]["paid_to_participating_vendors"] == "114.84"
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 400


def _void_handovers(db, project_id):
    from datetime import datetime, timezone
    from app.models import AgentCashHandover
    for h in db.query(AgentCashHandover).filter_by(project_id=project_id):
        h.voided_at = datetime.now(timezone.utc)
        h.void_reason = "test"
    db.commit()


def test_a_not_yet_step_needs_a_note_at_reconcile(client, users, db, client_row):
    project_id = full_flow_project(client, users, db, client_row)
    _void_handovers(db, project_id)
    res = _post(client, users["manager"], project_id, "reconcile")
    assert res.status_code == 400 and "Cash handed to agent (Agent A)" in res.json()["detail"]
    assert "Vendor keeps" not in res.json()["detail"] and "Agent commission" not in res.json()["detail"]
    notes = {"handed_to_agent:Agent A": "Agent collects next week"}
    assert _post(client, users["manager"], project_id, "reconcile", {"notes": notes}).status_code == 200


def test_a_not_yet_step_after_reconcile_blocks_finalize(client, users, db, client_row, cleared):
    project_id = full_flow_project(client, users, db, client_row)
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 200
    _void_handovers(db, project_id)
    res = _post(client, users["cfo"], project_id, "finalize")
    assert res.status_code == 400
    assert res.json()["detail"].startswith("A difference appeared after Reconcile with no note: Cash handed to agent")


def _group_bill_problem(db, client_row, project_id):
    """A group company vendor on the project with a mismatched bill, so it blocks Reconcile."""
    from tests.settlement_fixtures import bill_with_lines, code_for, plain_vendor
    v = plain_vendor(db, n=30)
    v.is_group_company = True
    db.commit()
    bill_id = bill_with_lines(db, v, [(code_for(v, client_row, project_id=project_id), 60.0)], taxable=100.0)
    return bill_id, f"VB-{bill_id}"


RESTRICTED = "A restricted bill needs reconciliation."


def test_group_company_bills_are_masked_for_roles_that_cannot_see_them(client, users, db, client_row):
    project_id = full_flow_project(client, users, db, client_row)
    bill_id, number = _group_bill_problem(db, client_row, project_id)
    url = f"/api/projects/{project_id}/settlement"
    cfo = client.get(url, headers=auth_header(users["cfo"])).json()["settlement"]
    assert bill_id in [r["bill_id"] for r in cfo["bill_allocations"]]
    assert any(number in b for b in cfo["blockers"])
    fm = client.get(url, headers=auth_header(users["manager"])).json()["settlement"]
    assert bill_id not in [r["bill_id"] for r in fm["bill_allocations"]]
    assert len(fm["bill_allocations"]) == len(cfo["bill_allocations"]) - 1
    assert not any(number in b for b in fm["blockers"]) and RESTRICTED in fm["blockers"]
    res = _post(client, users["manager"], project_id, "reconcile")
    assert res.status_code == 400 and number not in res.json()["detail"] and RESTRICTED in res.json()["detail"]


def test_group_company_payouts_and_information_are_masked(client, users, db, client_row):
    from tests.settlement_fixtures import bill_with_lines, code_for, plain_vendor
    project_id = full_flow_project(client, users, db, client_row)
    other_project = plain_project(db, client_row)
    v = plain_vendor(db, n=31)
    v.is_group_company = True
    db.commit()
    bill_id = bill_with_lines(db, v, [(code_for(v, client_row, project_id=other_project), 50.0)], taxable=50.0)
    approval_id = _paid_payout(db, v, bill_id, 50)
    url = f"/api/projects/{other_project}/settlement"
    cfo = client.get(url, headers=auth_header(users["cfo"])).json()["settlement"]
    assert UNLINKED.format(approval_id) in cfo["information"]
    fm = client.get(url, headers=auth_header(users["manager"])).json()["settlement"]
    assert fm["information"] == [RESTRICTED] and not fm["bill_allocations"]


def test_snapshot_versions_mask_group_company_bills_but_store_them(client, users, db, client_row, cleared):
    from tests.settlement_fixtures import code_for, plain_vendor, release_payout
    project_id = full_flow_project(client, users, db, client_row)
    v = plain_vendor(db, n=32)
    v.is_group_company = True
    db.commit()
    release_payout(db, v, code_for(v, client_row, agreed_cost=500), 300)
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 200
    assert _post(client, users["cfo"], project_id, "finalize").status_code == 200
    snap = db.query(SettlementSnapshot).filter_by(project_id=project_id).one()
    assert len(snap.snapshot["settlement"]["bill_allocations"]) == 2
    url = f"/api/projects/{project_id}/settlement/versions/1"
    assert len(client.get(url, headers=auth_header(users["cfo"])).json()["settlement"]["bill_allocations"]) == 2
    fm = client.get(url, headers=auth_header(users["manager"])).json()
    assert len(fm["settlement"]["bill_allocations"]) == 1 and fm["hash_valid"] is True
    live = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["manager"])).json()
    assert len(live["settlement"]["bill_allocations"]) == 1


def test_cash_in_hand_counts_every_receipt_on_the_project(client, users, db, client_row):
    from app.services.numbering import business_date
    from tests.settlement_fixtures import cash_agent, code_for, plain_vendor
    project_id = full_flow_project(client, users, db, client_row)
    v = plain_vendor(db, n=40)
    code = code_for(v, client_row, agreed_cost=10_000)
    receipt = {"direction": "IN", "entry_date": str(business_date()), "amount": 500, "assignment_ids": [code],
               "cash_agent_id": cash_agent(db, rate=2.0, name="Other Carrier").id, "vendor_id": v.id}
    assert client.post("/api/cash", json=receipt, headers=auth_header(users["manager"])).status_code == 201
    s = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    keyed = {(st["key"], st["party"]): st for st in s["steps"]}
    assert keyed[("cash_received", None)]["actual"] == "113.01"  # step 8 stays flow-only
    assert s["reconciliation"]["cash_received"] == "613.01"
    assert s["reconciliation"]["handed_to_agents"] == "104.00"
    assert s["reconciliation"]["cash_in_hand"] == "509.01"
