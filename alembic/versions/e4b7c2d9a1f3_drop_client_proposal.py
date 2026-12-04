"""clients carry only the MOU: drop the proposal file columns

Revision ID: e4b7c2d9a1f3
Revises: d8e2f4a6c1b9
Create Date: 2026-11-27 12:00:00.000000

Idempotent on purpose: production applies the same statements at startup
(app/schema_upgrades.py), so this revision may run against a schema that
already dropped them.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import CLIENT_PROPOSAL_DROPPED

revision: str = 'e4b7c2d9a1f3'
down_revision: Union[str, None] = 'd8e2f4a6c1b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for stmt in CLIENT_PROPOSAL_DROPPED:
        op.execute(stmt)


def downgrade() -> None:
    op.execute(
        "ALTER TABLE clients"
        " ADD COLUMN IF NOT EXISTS proposal_path VARCHAR(500),"
        " ADD COLUMN IF NOT EXISTS proposal_name VARCHAR(200)"
    )
