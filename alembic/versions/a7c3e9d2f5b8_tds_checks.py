"""tds checks: the vendor's PAN status, and clients' Form 16A certificates

Revision ID: a7c3e9d2f5b8
Revises: f2c8a5e1b7d4
Create Date: 2026-12-02 17:00:00.000000

Idempotent on purpose: production applies the same statements at startup
(app/schema_upgrades.py), so this revision may run against a schema that
already has them.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import TDS_CHECKS

revision: str = 'a7c3e9d2f5b8'
down_revision: Union[str, None] = 'f2c8a5e1b7d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for stmt in TDS_CHECKS:
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS client_tds_certificates")
    op.execute("ALTER TABLE vendors DROP COLUMN IF EXISTS pan_status, DROP COLUMN IF EXISTS pan_checked_at")
