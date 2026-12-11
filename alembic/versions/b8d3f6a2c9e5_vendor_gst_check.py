"""the vendor GST check (GSTIN active on the invoice date, returns filed) on each vendor invoice

Revision ID: b8d3f6a2c9e5
Revises: e6b2d8f4a1c3
Create Date: 2026-12-11 18:00:00.000000

Idempotent on purpose: production applies the same statements at startup
(app/schema_upgrades.py), so this revision may run against a schema that already has them.
"""
from typing import Sequence, Union

from alembic import op

from app.schema_upgrades import VENDOR_GST_CHECK

revision: str = 'b8d3f6a2c9e5'
down_revision: Union[str, None] = 'e6b2d8f4a1c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for stmt in VENDOR_GST_CHECK:
        op.execute(stmt)


def downgrade() -> None:
    op.execute(
        "ALTER TABLE vendor_invoices DROP COLUMN IF EXISTS gst_check_status, "
        "DROP COLUMN IF EXISTS gst_check_message, DROP COLUMN IF EXISTS gst_checked_at"
    )
