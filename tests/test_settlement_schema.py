from decimal import Decimal

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import InternalError, ProgrammingError

from app.database import engine
from app.models import Project, SettlementEvent, SettlementSnapshot, User


def _columns(table):
    return {c["name"] for c in inspect(engine).get_columns(table)}


def test_new_columns_exist():
    assert {"bill_share_rate", "cash_return_fee_rate"} <= _columns("vendors")
    assert {"gross_amount", "voided_at", "voided_by_id", "void_reason", "replaces_entry_id"} <= _columns("cash_entries")
    assert {"agent_commission_rate", "agent_commission_amount"} <= _columns("client_invoices")


def test_new_tables_exist():
    tables = set(inspect(engine).get_table_names())
    assert {"agent_cash_handovers", "project_settlements", "settlement_snapshots", "settlement_events",
            "cash_receipt_corrections", "invoice_agent_events"} <= tables


@pytest.fixture
def snapshot(db, users, client_row):
    project = Project(code="SCHEMA-1", title="Schema", client_id=client_row.id)
    db.add(project)
    db.flush()
    row = SettlementSnapshot(project_id=project.id, version=1, snapshot={"a": "1"}, content_hash="x" * 64,
                             finalized_by_id=users["ceo"].id)
    db.add(row)
    db.commit()
    return row


def test_snapshot_rows_cannot_be_updated(db, snapshot):
    with pytest.raises((InternalError, ProgrammingError), match="insert-only"):
        db.execute(text("UPDATE settlement_snapshots SET content_hash = 'y' WHERE id = :id"), {"id": snapshot.id})
        db.commit()
    db.rollback()


def test_snapshot_rows_cannot_be_deleted(db, snapshot):
    with pytest.raises((InternalError, ProgrammingError), match="insert-only"):
        db.execute(text("DELETE FROM settlement_snapshots WHERE id = :id"), {"id": snapshot.id})
        db.commit()
    db.rollback()


def test_the_admin_wipe_flag_allows_delete(db, snapshot):
    snapshot_id = snapshot.id  # read before the delete: the commit expires the instance
    db.execute(text("SET LOCAL o2.allow_wipe = 'on'"))
    db.execute(text("DELETE FROM settlement_snapshots WHERE id = :id"), {"id": snapshot_id})
    db.commit()
    assert db.get(SettlementSnapshot, snapshot_id) is None


def test_settlement_events_are_insert_only(db, users, snapshot):
    event = SettlementEvent(project_id=snapshot.project_id, from_status="Reconciled", to_status="Finalized",
                            snapshot_id=snapshot.id, user_id=users["ceo"].id)
    db.add(event)
    db.commit()
    with pytest.raises((InternalError, ProgrammingError), match="insert-only"):
        db.execute(text("UPDATE settlement_events SET reason = 'x' WHERE id = :id"), {"id": event.id})
        db.commit()
    db.rollback()


def test_rates_are_numeric(db):
    from app.models import Vendor

    v = Vendor(business_name="N", email="n@n.example", bill_share_rate=Decimal("99"), cash_return_fee_rate=Decimal("1.4"))
    db.add(v)
    db.commit()
    db.refresh(v)
    assert v.cash_return_fee_rate == Decimal("1.4000")


def test_gate_tables_and_batch_id_exist():
    tables = set(inspect(engine).get_table_names())
    assert {"compliance_gates", "ca_clearance_events"} <= tables
    assert "batch_id" in _columns("invoice_agent_events")


def test_clearance_events_are_insert_only(db, users):
    from app.models import CaClearanceEvent
    e = CaClearanceEvent(gate_key="cash_settlement", action="enabled", document_path="x", document_name="x.pdf",
                         document_sha256="0" * 64, user_id=users["ceo"].id)
    db.add(e)
    db.commit()
    with pytest.raises((InternalError, ProgrammingError), match="insert-only"):
        db.execute(text("UPDATE ca_clearance_events SET note = 'x' WHERE id = :id"), {"id": e.id})
        db.commit()
    db.rollback()


def test_insert_only_triggers_are_replaced_in_place_and_idempotent(db, snapshot):
    from app.schema_upgrades import INSERT_ONLY_TABLES, insert_only_trigger
    statements = [stmt for table in INSERT_ONLY_TABLES for stmt in insert_only_trigger(table)]
    assert statements and all(stmt.startswith("CREATE OR REPLACE TRIGGER") for stmt in statements)
    for _ in range(2):
        for stmt in statements:
            db.execute(text(stmt))
    db.commit()
    with pytest.raises((InternalError, ProgrammingError), match="insert-only"):
        db.execute(text("UPDATE settlement_snapshots SET content_hash = 'y' WHERE id = :id"), {"id": snapshot.id})
        db.commit()
    db.rollback()
