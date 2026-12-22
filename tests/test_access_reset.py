from sqlalchemy import text

from app.database import engine
from app.models import Invitation, User, UserRole
from app.models.enums import InvitationStatus
from app.schema_upgrades import reset_access_once
from tests.conftest import auth_header


def _job(name: str) -> str:
    with engine.begin() as conn:  # each test claims its own job name
        conn.execute(text("CREATE TABLE IF NOT EXISTS one_time_jobs (name TEXT PRIMARY KEY, ran_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        conn.execute(text("DELETE FROM one_time_jobs WHERE name = :n"), {"n": name})
    return name


def test_reset_keeps_one_admin_and_revokes_everyone_else(client, users, db):
    keep = users["exec"]
    reset_access_once(engine, _job("test-reset"), keep.email)
    db.expire_all()
    assert (db.get(User, keep.id).is_active, db.get(User, keep.id).role) == (True, UserRole.ADMIN_CEO)
    assert db.get(User, users["ceo"].id).is_active is False
    # A revoked user's session stops working at once; the kept admin's still works.
    assert client.get("/api/auth/me", headers=auth_header(users["ceo"])).status_code == 401
    assert client.get("/api/auth/me", headers=auth_header(keep)).status_code == 200
    assert [m["email"] for m in client.get("/api/team/members", headers=auth_header(keep)).json()] == [keep.email]


def test_reset_runs_once_and_never_without_the_kept_admin(users, db):
    reset_access_once(engine, _job("test-missing"), "nobody@optiminastic.com")
    db.expire_all()
    assert all(u.is_active for u in db.query(User).all())
    reset_access_once(engine, "test-missing", users["exec"].email)  # already claimed: does nothing
    db.expire_all()
    assert all(u.is_active for u in db.query(User).all())


def test_a_revoked_member_can_be_invited_back(client, users, db):
    keep = users["exec"]
    reset_access_once(engine, _job("test-reinvite"), keep.email)
    res = client.post("/api/team/invitations", headers=auth_header(keep),
                      json={"email": "ceo@optiminastic.com", "name": "Back Again", "role": "FINANCE_MANAGER"})
    assert res.status_code == 200, res.text
    token = db.query(Invitation).filter(Invitation.email == "ceo@optiminastic.com", Invitation.status == InvitationStatus.PENDING).one().token
    accepted = client.post(f"/api/auth/invite/{token}/accept", json={"password": "a-new-Passw0rd!", "name": "Back Again"})
    assert accepted.status_code == 200, accepted.text
    db.expire_all()
    back = db.get(User, users["ceo"].id)
    assert (back.is_active, back.role, back.name) == (True, UserRole.FINANCE_MANAGER, "Back Again")


def test_delete_keeps_only_one_admin_and_all_the_records(client, users, db):
    from app.models import AuditLog, Project, SettlementEvent
    from app.schema_upgrades import delete_users_once

    keep, gone = users["exec"], users["ceo"]
    project = Project(code="KEEP-1", title="Kept project", created_by_id=gone.id)
    db.add(project)
    db.flush()
    # An insert-only history row: the job must still empty its user link.
    event = SettlementEvent(project_id=project.id, from_status="OPEN", to_status="RECONCILED", user_id=gone.id)
    db.add(event)
    db.commit()
    audit_count = db.query(AuditLog).count()
    delete_users_once(engine, _job("test-delete"), keep.email)
    db.expire_all()
    assert [(u.email, u.role) for u in db.query(User).all()] == [(keep.email, UserRole.ADMIN_CEO)]
    assert db.query(Invitation).count() == 0
    kept_project = db.get(Project, project.id)
    assert kept_project is not None and kept_project.created_by_id is None
    assert db.get(SettlementEvent, event.id).user_id is None
    assert db.query(AuditLog).count() == audit_count
    assert client.get("/api/auth/me", headers=auth_header(keep)).status_code == 200


def test_delete_does_nothing_without_the_kept_admin(users, db):
    from app.schema_upgrades import delete_users_once

    before = db.query(User).count()
    delete_users_once(engine, _job("test-delete-missing"), "nobody@optiminastic.com")
    db.expire_all()
    assert db.query(User).count() == before
