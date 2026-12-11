"""tiered payout approvals: Head of Finance, CFO, and the CEO from Rs 10 lakh

Revision ID: e6b2d8f4a1c3
Revises: c4e8a2f6d1b9
Create Date: 2026-12-11 12:00:00.000000

Idempotent on purpose: production applies the same statements at startup
(app/schema_upgrades.py), so this revision may run against a schema that already has them.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import PAYOUT_STAGES

revision: str = 'e6b2d8f4a1c3'
down_revision: Union[str, None] = 'c4e8a2f6d1b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ALTER TYPE ... ADD VALUE cannot share a transaction with statements that use the value.
    with op.get_context().autocommit_block():
        for stmt in PAYOUT_STAGES:
            op.execute(stmt)


def downgrade() -> None:
    # Postgres cannot drop an enum value; payouts in the new statuses must be changed by hand first.
    op.execute("DROP TRIGGER IF EXISTS payout_stage_approvals_insert_only ON payout_stage_approvals")
    op.execute("DROP TABLE IF EXISTS payout_stage_approvals")
    op.execute("ALTER TABLE payment_approvals DROP COLUMN IF EXISTS approval_round")
