from app.models import AuditLog, User
from tests.conftest import auth_header


def test_admin_revokes_a_member_and_their_session_stops(client, users, db):
    ceo, member = users["ceo"], users["exec"]
    res = client.post(f"/api/team/members/{member.id}/revoke", headers=auth_header(ceo))
    assert res.status_code == 200, res.text
    assert res.json()["is_active"] is False
    db.expire_all()
    assert db.get(User, member.id).is_active is False
    assert client.get("/api/auth/me", headers=auth_header(member)).status_code == 401
    emails = [m["email"] for m in client.get("/api/team/members", headers=auth_header(ceo)).json()]
    assert member.email not in emails
    assert db.query(AuditLog).filter(AuditLog.action == "Revoked access").count() == 1


def test_revoke_guards(client, users):
    ceo = users["ceo"]
    assert client.post(f"/api/team/members/{ceo.id}/revoke", headers=auth_header(ceo)).status_code == 400
    assert client.post("/api/team/members/999999/revoke", headers=auth_header(ceo)).status_code == 404
    other = users["exec"]
    assert client.post(f"/api/team/members/{ceo.id}/revoke", headers=auth_header(other)).status_code == 403
