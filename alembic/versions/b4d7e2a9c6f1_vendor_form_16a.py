"""vendor Form 16A: the certificate we issue each vendor per quarter for the TDS we deducted

Revision ID: b4d7e2a9c6f1
Revises: a9e4c1d7b3f2
Create Date: 2026-12-24 12:00:00.000000

Idempotent on purpose: production applies the same statements at startup
(app/schema_upgrades.py), so this revision may run against a schema that already has them.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import VENDOR_FORM_16A

revision: str = 'b4d7e2a9c6f1'
down_revision: Union[str, None] = 'a9e4c1d7b3f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for stmt in VENDOR_FORM_16A:
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS vendor_tds_certificates")
