"""Ops role: records cash, nothing else

Revision ID: a9e4c1d7b3f2
Revises: f3a9c6e2d8b1
Create Date: 2026-12-23 11:00:00.000000

Idempotent on purpose: production applies the same statement at startup (app/schema_upgrades.py).
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import OPERATIONS_ROLE

revision: str = 'a9e4c1d7b3f2'
down_revision: Union[str, None] = 'f3a9c6e2d8b1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for stmt in OPERATIONS_ROLE:
            op.execute(stmt)


def downgrade() -> None:
    pass  # PostgreSQL cannot drop an enum value
