"""Optiminastic's Form 26AS per quarter, read with Sandbox, and clients' TAN to match it

Revision ID: c2e7a9d4f1b6
Revises: b8d3f6a2c9e5
Create Date: 2026-12-11 20:00:00.000000

Idempotent on purpose: production applies the same statements at startup
(app/schema_upgrades.py), so this revision may run against a schema that already has them.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import FORM_26AS

revision: str = 'c2e7a9d4f1b6'
down_revision: Union[str, None] = 'b8d3f6a2c9e5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for stmt in FORM_26AS:
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS form_26as_deductors")
    op.execute("DROP TABLE IF EXISTS form_26as_statements")
    op.execute("DROP INDEX IF EXISTS ix_clients_tan")
    op.execute("ALTER TABLE clients DROP COLUMN IF EXISTS tan")
