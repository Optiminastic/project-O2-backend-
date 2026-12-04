"""cash agents: their own list, and each cash entry recorded through one

Revision ID: f2c8a5e1b7d4
Revises: e4b7c2d9a1f3
Create Date: 2026-11-27 13:00:00.000000

Idempotent on purpose: production applies the same statements at startup
(app/schema_upgrades.py), so this revision may run against a schema that
already has them. The built-in Group Co cash agent is created at startup.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import CASH_AGENTS

revision: str = 'f2c8a5e1b7d4'
down_revision: Union[str, None] = 'e4b7c2d9a1f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for stmt in CASH_AGENTS:
        op.execute(stmt)


def downgrade() -> None:
    op.execute(
        "ALTER TABLE cash_entries"
        " DROP COLUMN IF EXISTS cash_agent_id, DROP COLUMN IF EXISTS commission_rate,"
        " DROP COLUMN IF EXISTS commission_amount, DROP COLUMN IF EXISTS vendor_id"
    )
    op.execute("DROP TABLE IF EXISTS cash_agents")
