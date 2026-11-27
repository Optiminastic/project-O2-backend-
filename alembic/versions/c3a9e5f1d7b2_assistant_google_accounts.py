"""Ask O2 Google accounts (Gmail, Sheets and Drive), one per user.

Revision ID: c3a9e5f1d7b2
Revises: a3c8e1f5b9d2
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c3a9e5f1d7b2"
down_revision: Union[str, None] = "a3c8e1f5b9d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "assistant_google_accounts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("scopes", sa.Text, nullable=False, server_default=""),
        sa.Column("tokens", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("assistant_google_accounts")
