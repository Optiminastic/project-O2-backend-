import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.database import SessionLocal
from app.models import Project, ProjectSettlement, SETTLEMENT_FINALIZED
from app.services.locks import assert_not_finalized, lock_projects, projects_of_codes, settlement_status
from tests.settlement_fixtures import code_for, plain_vendor, run_while_locked


def test_a_project_without_a_settlement_row_is_draft(db, client_row):
    code = code_for(plain_vendor(db), client_row)
    (project_id,) = projects_of_codes(db, [code])
    assert settlement_status(db, project_id) == "Draft"


def test_finalized_projects_are_guarded(db, client_row):
    code = code_for(plain_vendor(db), client_row)
    (project_id,) = projects_of_codes(db, [code])
    db.add(ProjectSettlement(project_id=project_id, status=SETTLEMENT_FINALIZED))
    db.commit()
    with pytest.raises(HTTPException) as exc:
        assert_not_finalized(db, [project_id])
    assert exc.value.status_code == 409
    assert exc.value.detail == "This project's settlement is finalized."


def test_lock_projects_takes_row_locks(db, client_row):
    code = code_for(plain_vendor(db), client_row)
    (project_id,) = projects_of_codes(db, [code])
    lock_projects(db, [project_id, project_id])
    other = SessionLocal()
    try:
        other.execute(text("SET lock_timeout = '200ms'"))
        with pytest.raises(Exception, match="lock"):
            other.query(Project).filter(Project.id == project_id).with_for_update().one()
    finally:
        other.rollback()
        other.close()
        db.rollback()


def test_run_while_locked_blocks_the_request_until_commit(db, client_row):
    code = code_for(plain_vendor(db), client_row)
    (project_id,) = projects_of_codes(db, [code])

    def request():
        with SessionLocal() as session:
            lock_projects(session, [project_id])
            return settlement_status(session, project_id)

    def finalize(holder):
        holder.add(ProjectSettlement(project_id=project_id, status=SETTLEMENT_FINALIZED))

    result = run_while_locked(lambda s: lock_projects(s, [project_id]), request, finalize)
    assert result == SETTLEMENT_FINALIZED
