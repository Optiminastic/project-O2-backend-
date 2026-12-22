"""payout approval table: OM, CM, Head of Finance, CFO and Admin by amount; Compliance Manager role

Revision ID: f3a9c6e2d8b1
Revises: c2e7a9d4f1b6
Create Date: 2026-12-22 13:00:00.000000

Idempotent on purpose: production applies the same statements at startup
(app/schema_upgrades.py), so this revision may run against a schema that already has them.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import APPROVAL_TABLE

revision: str = 'f3a9c6e2d8b1'
down_revision: Union[str, None] = 'c2e7a9d4f1b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ALTER TYPE ... ADD VALUE cannot share a transaction with statements that use the value.
    with op.get_context().autocommit_block():
        for stmt in APPROVAL_TABLE:
            op.execute(stmt)


def downgrade() -> None:
    # Postgres cannot drop an enum value; users and payouts in the new values must be changed by hand first.
    op.execute("ALTER TABLE payment_approvals DROP COLUMN IF EXISTS approval_scheme")
