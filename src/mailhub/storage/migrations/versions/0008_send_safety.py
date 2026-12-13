"""send safety: undo window and user action on outbox rows, send audit

Revision ID: 0008
Revises: 0007

If another branch also adds a 0008, renumber this one on merge so the history stays one line.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("pending_operation") as b:
        b.add_column(sa.Column("not_before", sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column("intent_token", sa.String(length=64), nullable=True))
    op.create_table(
        "send_audit",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("account_label", sa.String(length=320), nullable=False),
        sa.Column("draft_id", sa.Integer(), nullable=True),
        sa.Column("op_id", sa.Integer(), nullable=True),
        sa.Column("from_addr", sa.String(length=998), nullable=False),
        sa.Column("to_addrs", sa.JSON(), nullable=False),
        sa.Column("cc_addrs", sa.JSON(), nullable=False),
        sa.Column("bcc_addrs", sa.JSON(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("message_id", sa.String(length=998), nullable=False),
        sa.Column("trigger", sa.String(length=60), nullable=False),
        sa.Column("intent_token", sa.String(length=64), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "QUEUED",
                "HELD",
                "UNDONE",
                "SENT",
                "FAILED",
                "REFUSED",
                name="sendstatus",
                native_enum=False,
            ),
            nullable=False,
        ),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("not_before", sa.DateTime(timezone=True), nullable=True),
        sa.Column("history", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["account.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("intent_token"),
    )
    op.create_index("ix_send_audit_created_at", "send_audit", ["created_at"])
    op.create_index("ix_send_audit_account_id", "send_audit", ["account_id"])


def downgrade() -> None:
    op.drop_index("ix_send_audit_account_id", table_name="send_audit")
    op.drop_index("ix_send_audit_created_at", table_name="send_audit")
    op.drop_table("send_audit")
    with op.batch_alter_table("pending_operation") as b:
        b.drop_column("intent_token")
        b.drop_column("not_before")
