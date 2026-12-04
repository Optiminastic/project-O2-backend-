"""project mou: when the client MOU was last emailed

Revision ID: b3d7f1a9c5e2
Revises: a7c3e9d2f5b8
Create Date: 2026-12-04 12:00:00.000000

Idempotent on purpose: production applies the same statement at startup
(app/schema_upgrades.py), so this revision may run against a schema that
already has it.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import PROJECT_MOU

revision: str = 'b3d7f1a9c5e2'
down_revision: Union[str, None] = 'a7c3e9d2f5b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for stmt in PROJECT_MOU:
        op.execute(stmt)


def downgrade() -> None:
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS mou_sent_at")
