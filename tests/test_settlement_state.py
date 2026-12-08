import pytest
from sqlalchemy import text

from app.models import SettlementSnapshot
from tests.conftest import auth_header
from tests.settlement_fixtures import assigned_vendor, full_flow_project, plain_project  # flowchart project end to end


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
    assert res.status_code == 409 or res.status_code == 400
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
    from tests.settlement_fixtures import lineless_bill, plain_vendor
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


def test_an_unlinked_paid_payout_blocks_only_a_participating_project(client, users, db, client_row):
    from app.models import ApprovalStatus, PaymentApproval, PayoutAllocation
    from tests.settlement_fixtures import lineless_bill
    project_id = full_flow_project(client, users, db, client_row)
    other_project = plain_project(db, client_row)
    ids = []
    for pid, n in ((project_id, 8), (other_project, 9)):
        v = assigned_vendor(db, pid, n=n)
        bill_id = lineless_bill(db, v, pid, taxable=50.0, gst=9.0, tds=1.0)
        approval = PaymentApproval(payee_name=v.business_name, amount=50, vendor_id=v.id, vendor_invoice_id=bill_id,
                                   status=ApprovalStatus.PAYMENT_RELEASED)
        db.add(approval)
        db.flush()
        db.add(PayoutAllocation(approval_id=approval.id, vendor_invoice_id=bill_id, line_id=None, amount=50))
        db.commit()
        ids.append(approval.id)
    flow = client.get(f"/api/projects/{project_id}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    plain = client.get(f"/api/projects/{other_project}/settlement", headers=auth_header(users["exec"])).json()["settlement"]
    message = "Payout #{} is not tied to a bill line; Finance must reconcile it."
    assert message.format(ids[0]) in flow["blockers"]
    assert not plain["blockers"] and message.format(ids[1]) in plain["information"]
    assert _post(client, users["manager"], project_id, "reconcile").status_code == 400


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


def test_unknown_project_is_404(client, users):
    assert client.get("/api/projects/99999/settlement", headers=auth_header(users["exec"])).status_code == 404
