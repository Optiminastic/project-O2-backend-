from app.models import AuditLog, CaClearanceEvent
from app.services import compliance_gate
from tests.conftest import auth_header

LETTER = b"%PDF-1.4 CA clearance letter"
URL = "/api/compliance/cash-settlement"


def _enable(client, user, letter=LETTER, note="Cleared by ABC & Co"):
    files = {"letter": ("clearance.pdf", letter, "application/pdf")} if letter is not None else None
    return client.post(f"{URL}/enable", files=files, data={"note": note}, headers=auth_header(user))


def test_off_by_default(client, users, db):
    assert compliance_gate.is_cleared(db) is False
    assert client.get(URL, headers=auth_header(users["coordinator"])).json()["enabled"] is False


def test_only_the_ceo_can_switch(client, users):
    assert _enable(client, users["cfo"]).status_code == 403
    assert client.post(f"{URL}/disable", json={"reason": "x"}, headers=auth_header(users["cfo"])).status_code == 403


def test_enabling_needs_a_pdf_letter(client, users):
    assert _enable(client, users["ceo"], letter=None).status_code == 422
    res = client.post(f"{URL}/enable", files={"letter": ("a.txt", b"hi", "text/plain")}, headers=auth_header(users["ceo"]))
    assert res.status_code == 400


def test_enable_then_disable_keeps_the_letter_and_the_history(client, users, db):
    assert _enable(client, users["ceo"]).status_code == 200
    assert compliance_gate.is_cleared(db) is True
    assert client.post(f"{URL}/disable", json={"reason": ""}, headers=auth_header(users["ceo"])).status_code == 422
    assert client.post(f"{URL}/disable", json={"reason": "CA asked for more documents"}, headers=auth_header(users["ceo"])).status_code == 200
    db.expire_all()
    assert compliance_gate.is_cleared(db) is False
    events = db.query(CaClearanceEvent).order_by(CaClearanceEvent.id).all()
    assert [e.action for e in events] == ["enabled", "disabled"]
    assert events[0].document_path and len(events[0].document_sha256) == 64
    actions = [a.action for a in db.query(AuditLog).all()]
    assert "CA clearance turned on" in actions and "CA clearance turned off" in actions


def test_letter_download_is_ceo_and_cfo_only_and_audited(client, users, db):
    _enable(client, users["ceo"])
    event_id = db.query(CaClearanceEvent).one().id
    assert client.get(f"{URL}/letters/{event_id}", headers=auth_header(users["manager"])).status_code == 403
    res = client.get(f"{URL}/letters/{event_id}", headers=auth_header(users["cfo"]), follow_redirects=False)
    assert res.status_code in (200, 307)
    assert db.query(AuditLog).filter(AuditLog.action == "Downloaded CA clearance letter").count() == 1


def test_history_and_letters_are_ceo_and_cfo_only(client, users, db):
    _enable(client, users["ceo"])
    event_id = db.query(CaClearanceEvent).one().id
    for role in ("manager", "exec", "coordinator"):
        assert client.get(f"{URL}/history", headers=auth_header(users[role])).status_code == 403
        assert client.get(f"{URL}/letters/{event_id}", headers=auth_header(users[role])).status_code == 403
        assert client.get(URL, headers=auth_header(users[role])).status_code == 200  # status stays visible
    assert client.get(f"{URL}/history", headers=auth_header(users["cfo"])).status_code == 200
    assert _enable(client, users["cfo"]).status_code == 403  # the CFO views, never switches


def test_re_enabling_needs_a_new_letter_and_keeps_the_old_one(client, users, db):
    assert _enable(client, users["ceo"], letter=b"%PDF-1.4 first letter").status_code == 200
    client.post(f"{URL}/disable", json={"reason": "CA asked for more documents"}, headers=auth_header(users["ceo"]))
    assert _enable(client, users["ceo"], letter=None).status_code == 422
    assert _enable(client, users["ceo"], letter=b"%PDF-1.4 second letter").status_code == 200
    first, _, second = db.query(CaClearanceEvent).order_by(CaClearanceEvent.id).all()
    assert first.document_path != second.document_path
    assert first.document_sha256 != second.document_sha256
    from app.models import ComplianceGate
    assert db.query(ComplianceGate).filter_by(key="cash_settlement").one().current_event_id == second.id
    old = client.get(f"{URL}/letters/{first.id}", headers=auth_header(users["ceo"]), follow_redirects=False)
    assert old.status_code in (200, 307)  # the earlier letter stays on record


def test_a_missing_gate_row_reads_as_off_and_is_recreated_on_switching(client, users, db):
    from app.models import ComplianceGate
    assert _enable(client, users["ceo"]).status_code == 200
    status = client.get(URL, headers=auth_header(users["exec"])).json()
    assert status["enabled"] is True and status["by_name"] == users["ceo"].name and status["since"]
    assert _enable(client, users["ceo"]).status_code == 409  # already on
    db.query(ComplianceGate).delete()  # what the admin wipe does
    db.commit()
    assert compliance_gate.is_cleared(db) is False and compliance_gate.is_cleared(db, lock=True) is False
    db.rollback()
    assert client.get(URL, headers=auth_header(users["exec"])).json()["enabled"] is False
    assert client.post(f"{URL}/disable", json={"reason": "x"}, headers=auth_header(users["ceo"])).status_code == 409
    assert _enable(client, users["ceo"]).status_code == 200
    db.expire_all()
    assert db.query(ComplianceGate).one().enabled is True
