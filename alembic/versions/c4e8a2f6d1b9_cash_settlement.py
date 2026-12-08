"""cash settlement: vendor rates, cash voids and gross, invoice agent capture, handovers, settlements

Revision ID: c4e8a2f6d1b9
Revises: b3d7f1a9c5e2
Create Date: 2026-12-08 12:00:00.000000

Idempotent on purpose: production applies the same statements at startup
(app/schema_upgrades.py), so this revision may run against a schema that already has them.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import HOUSE_AGENT_COMMISSION_BACKFILL, INSERT_ONLY_TABLES, SETTLEMENT

revision: str = 'c4e8a2f6d1b9'
down_revision: Union[str, None] = 'b3d7f1a9c5e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for stmt in SETTLEMENT:
        op.execute(stmt)
    op.execute(HOUSE_AGENT_COMMISSION_BACKFILL)


def downgrade() -> None:
    # Fresh environments only: this loses settlement history.
    for table in INSERT_ONLY_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {table}_insert_only ON {table}")
    op.execute("DROP FUNCTION IF EXISTS o2_insert_only()")
    op.execute("DROP TABLE IF EXISTS compliance_gates, ca_clearance_events, settlement_events, project_settlements, settlement_snapshots, "
               "cash_receipt_corrections, invoice_agent_events, agent_cash_handovers")
    op.execute("ALTER TABLE client_invoices DROP COLUMN IF EXISTS agent_commission_amount, "
               "DROP COLUMN IF EXISTS agent_commission_rate")
    op.execute("ALTER TABLE cash_entries DROP COLUMN IF EXISTS replaces_entry_id, DROP COLUMN IF EXISTS void_reason, "
               "DROP COLUMN IF EXISTS voided_by_id, DROP COLUMN IF EXISTS voided_at, DROP COLUMN IF EXISTS gross_amount")
    op.execute("ALTER TABLE vendors DROP COLUMN IF EXISTS cash_return_fee_rate, DROP COLUMN IF EXISTS bill_share_rate")
