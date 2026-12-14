"""inbox tabs: marketing mail and meeting invitations on each message row

Revision ID: 0013
Revises: 0012
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Plain ADD COLUMN, not a batch copy of ``message``: dropping the old table would take its
    # ON DELETE CASCADE children (bodies, tags, attachments) with it.
    op.add_column(
        "message", sa.Column("is_ad", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.add_column(
        "message",
        sa.Column("is_meeting", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "message",
        sa.Column("kinds_checked", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    conn = op.get_bind()
    # Rows already stored: no headers are kept, so mail accounts' rows wait for the backfill,
    # which reads their headers again from the server. Outlook on the web copies are classified
    # again on their next collection.
    conn.execute(
        sa.text(
            "UPDATE message SET kinds_checked = 0 WHERE account_id IN "
            "(SELECT id FROM account WHERE kind != 'WEB')"
        )
    )
    # What the cached attachment lists already show: a calendar invite.
    conn.execute(
        sa.text(
            "UPDATE message SET is_meeting = 1 WHERE id IN (SELECT message_id FROM attachment "
            "WHERE lower(content_type) IN ('text/calendar', 'application/ics', "
            "'text/x-vcalendar') OR lower(filename) LIKE '%.ics')"
        )
    )


def downgrade() -> None:
    # SQLite's own DROP COLUMN (3.35+), not a batch copy: copying ``message`` would drop the old
    # table, and its ON DELETE CASCADE children (bodies, tags, attachments) with it.
    for column in ("kinds_checked", "is_meeting", "is_ad"):
        op.execute(f"ALTER TABLE message DROP COLUMN {column}")
