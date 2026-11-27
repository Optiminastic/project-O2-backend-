"""a client's MOU and proposal files

Revision ID: d8e2f4a6c1b9
Revises: c3a9e5f1d7b2
Create Date: 2026-11-23 12:00:00.000000

Idempotent on purpose: production applies the same statements at startup
(app/schema_upgrades.py), so this revision may run against a schema that
already has them.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import CLIENT_DOCUMENTS

revision: str = 'd8e2f4a6c1b9'
down_revision: Union[str, None] = 'c3a9e5f1d7b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for stmt in CLIENT_DOCUMENTS:
        op.execute(stmt)


def downgrade() -> None:
    op.execute(
        "ALTER TABLE clients"
        " DROP COLUMN IF EXISTS mou_path, DROP COLUMN IF EXISTS mou_name,"
        " DROP COLUMN IF EXISTS proposal_path, DROP COLUMN IF EXISTS proposal_name"
    )
