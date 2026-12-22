from decimal import Decimal

from app.models import AgentCashHandover
from app.services.numbering import business_date
from tests.conftest import auth_header
from tests.settlement_fixtures import cash_agent, code_for, participating_vendor, referral_agent, release_payout, run_while_locked

PDF = b"%PDF-1.4 signed slip"


def _project_with_cash(client, users, db, client_row, cash=113.01):
    v = participating_vendor(db)
    code = code_for(v, client_row)
    release_payout(db, v, code, 114.84)
    body = {"direction": "IN", "entry_date": str(business_date()), "amount": cash, "assignment_ids": [code],
            "cash_agent_id": cash_agent(db, rate=0.2).id, "vendor_id": v.id}
    assert client.post("/api/cash", json=body, headers=auth_header(users["manager"])).status_code == 201
    from app.services.locks import projects_of_codes
    (project_id,) = projects_of_codes(db, [code])
    return project_id


def _handover(client, user, project_id, agent_id, amount=104):
    return client.post(f"/api/projects/{project_id}/handovers",
                       json={"agent_id": agent_id, "amount": amount, "handover_date": str(business_date()),
                             "received_by": "Ramesh"}, headers=auth_header(user))


def test_record_and_evidence_states(client, users, db, client_row):
    project_id = _project_with_cash(client, users, db, client_row)
    agent = referral_agent(db)
    h = _handover(client, users["exec"], project_id, agent.id).json()
    assert h["state"] == "handed_over"
    up = client.post(f"/api/projects/{project_id}/handovers/{h['id']}/slip", files={"file": ("slip.pdf", PDF, "application/pdf")},
                     headers=auth_header(users["exec"]))
    assert up.status_code == 200 and up.json()["state"] == "slip_uploaded"
    own = client.post(f"/api/projects/{project_id}/handovers/{h['id']}/verify", headers=auth_header(users["exec"]))
    assert own.status_code == 403
    ok = client.post(f"/api/projects/{project_id}/handovers/{h['id']}/verify", headers=auth_header(users["manager"]))
    assert ok.status_code == 200 and ok.json()["state"] == "slip_verified"


def test_uploader_cannot_verify_even_as_manager(client, users, db, client_row):
    project_id = _project_with_cash(client, users, db, client_row)
    h = _handover(client, users["manager"], project_id, referral_agent(db).id).json()
    client.post(f"/api/projects/{project_id}/handovers/{h['id']}/slip", files={"file": ("slip.pdf", PDF, "application/pdf")},
                headers=auth_header(users["manager"]))
    res = client.post(f"/api/projects/{project_id}/handovers/{h['id']}/verify", headers=auth_header(users["manager"]))
    assert res.status_code == 403
    assert res.json()["detail"] == "The person who uploaded the slip cannot verify it."


def test_handovers_cannot_exceed_cash_received(client, users, db, client_row):
    project_id = _project_with_cash(client, users, db, client_row, cash=100)
    res = _handover(client, users["manager"], project_id, referral_agent(db).id, amount=104)
    assert res.status_code == 400
    assert res.json()["detail"] == "Only ₹100.00 of cash is left on this project to hand over."


def test_house_agent_handover_is_refused(client, users, db, client_row):
    from app.services.agents import house_agent
    project_id = _project_with_cash(client, users, db, client_row)
    res = _handover(client, users["manager"], project_id, house_agent(db).id)
    assert res.status_code == 400


def test_void_needs_a_reason_and_frees_the_cash(client, users, db, client_row):
    project_id = _project_with_cash(client, users, db, client_row, cash=113.01)
    agent = referral_agent(db)
    h = _handover(client, users["manager"], project_id, agent.id, amount=104).json()
    assert _handover(client, users["manager"], project_id, agent.id, amount=104).status_code == 400
    assert client.post(f"/api/projects/{project_id}/handovers/{h['id']}/void", json={"reason": ""},
                       headers=auth_header(users["ceo"])).status_code == 422
    assert client.post(f"/api/projects/{project_id}/handovers/{h['id']}/void", json={"reason": "x"},
                       headers=auth_header(users["exec"])).status_code == 403
    assert client.post(f"/api/projects/{project_id}/handovers/{h['id']}/void", json={"reason": "x"},
                       headers=auth_header(users["manager"])).status_code == 403
    v = client.post(f"/api/projects/{project_id}/handovers/{h['id']}/void", json={"reason": "Wrong agent"},
                    headers=auth_header(users["ceo"]))
    assert v.status_code == 200 and v.json()["state"] == "voided"
    assert _handover(client, users["manager"], project_id, agent.id, amount=104).status_code == 201
    listed = client.get(f"/api/projects/{project_id}/handovers", headers=auth_header(users["coordinator"])).json()
    assert len(listed) == 2  # the voided one is still listed


def test_concurrent_handovers_cannot_pass_the_cash(client, users, db, client_row):
    from app.services.locks import lock_projects
    project_id = _project_with_cash(client, users, db, client_row, cash=113.01)
    agent = referral_agent(db)

    def meanwhile(holder):
        holder.add(AgentCashHandover(project_id=project_id, agent_id=agent.id, amount=Decimal("60"),
                                     handover_date=business_date(), received_by="X"))

    res = run_while_locked(lambda h: lock_projects(h, [project_id]),
                           lambda: _handover(client, users["manager"], project_id, agent.id, amount=60), meanwhile)
    assert res.status_code == 400


def test_coordinator_cannot_record(client, users, db, client_row):
    project_id = _project_with_cash(client, users, db, client_row)
    assert _handover(client, users["coordinator"], project_id, referral_agent(db).id).status_code == 403


def test_a_verified_slip_cannot_be_replaced(client, users, db, client_row):
    project_id = _project_with_cash(client, users, db, client_row)
    h = _handover(client, users["exec"], project_id, referral_agent(db).id).json()
    slip = f"/api/projects/{project_id}/handovers/{h['id']}/slip"
    assert client.post(slip, files={"file": ("slip.pdf", PDF, "application/pdf")},
                       headers=auth_header(users["exec"])).status_code == 200
    assert client.post(f"/api/projects/{project_id}/handovers/{h['id']}/verify",
                       headers=auth_header(users["manager"])).status_code == 200
    again = client.post(slip, files={"file": ("other.pdf", PDF, "application/pdf")}, headers=auth_header(users["exec"]))
    assert again.status_code == 400
    assert again.json()["detail"] == "This slip is already verified. Void the handover and record it again to change the slip."
    db.expire_all()
    row = db.get(AgentCashHandover, h["id"])
    assert row.slip_name == "slip.pdf" and row.slip_verified_at is not None
