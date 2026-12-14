"""attachments: one row per attachment, listed across accounts (Sprint 4)

Revision ID: 0011
Revises: 0010
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "attachment",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "message_id",
            sa.Integer(),
            sa.ForeignKey("message.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("account.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("part_index", sa.Integer(), nullable=False),
        sa.Column("filename", sa.String(length=500), nullable=False, server_default=""),
        sa.Column(
            "content_type",
            sa.String(length=200),
            nullable=False,
            server_default="application/octet-stream",
        ),
        sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("content_id", sa.String(length=500), nullable=True),
        sa.Column("inline", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("remote_ref", sa.String(length=1000), nullable=True),
        sa.UniqueConstraint("message_id", "part_index", name="uq_attachment_part"),
    )
    op.create_index("ix_attachment_account", "attachment", ["account_id"])
    _backfill()


def _backfill() -> None:
    """Rows for bodies cached before this sprint: their JSON list is in parse order."""
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT b.message_id, m.account_id, b.attachments FROM message_body b "
            "JOIN message m ON m.id = b.message_id"
        )
    ).fetchall()
    insert = sa.text(
        "INSERT INTO attachment (message_id, account_id, part_index, filename, content_type, "
        'size, content_id, "inline") VALUES (:m, :a, :i, :f, :t, :s, :c, :n)'
    )
    for message_id, account_id, raw in rows:
        try:
            items = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except ValueError:
            continue
        for index, item in enumerate(items if isinstance(items, list) else []):
            if not isinstance(item, dict):
                continue
            conn.execute(
                insert,
                {
                    "m": message_id,
                    "a": account_id,
                    "i": index,
                    "f": str(item.get("filename") or "")[:500],
                    "t": str(item.get("content_type") or "application/octet-stream")[:200],
                    "s": int(item.get("size") or 0),
                    "c": item.get("content_id"),
                    "n": bool(item.get("inline")),
                },
            )


def downgrade() -> None:
    op.drop_index("ix_attachment_account", table_name="attachment")
    op.drop_table("attachment")
