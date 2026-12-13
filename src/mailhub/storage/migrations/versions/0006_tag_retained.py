"""tags kept by Message-ID while their message row is gone (TAG-4)

Revision ID: 0006
Revises: 0005

Numbered 0006 because Sprint 3 search may add 0005 in parallel. When both are merged, set
``down_revision`` here to "0005" so the history stays one line.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tag_retained",
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("message_id_header", sa.String(length=998), nullable=False),
        sa.Column("tag_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["account.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tag_id"], ["tag.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("account_id", "message_id_header", "tag_id"),
    )


def downgrade() -> None:
    op.drop_table("tag_retained")
