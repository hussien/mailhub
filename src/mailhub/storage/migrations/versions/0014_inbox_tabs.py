"""inbox tabs: marketing mail and meeting invitations on each message row

Revision ID: 0014
Revises: 0013

For a short time on 2026-12-14 main held this migration as a second "0013", next to
``0013_api_calendars``. A database stamped "0013" may therefore have run either of them, so
both steps here look at the schema first: the message columns are added only when missing,
and the calendar columns of ``0013_api_calendars`` are added when that one never ran.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _api_calendars_if_missing() -> None:
    if "remote_id" in _columns("calendar"):
        return
    path = Path(__file__).with_name("0013_api_calendars.py")
    spec = importlib.util.spec_from_file_location("mailhub_migration_0013_api_calendars", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.upgrade()


def upgrade() -> None:
    _api_calendars_if_missing()
    if "is_ad" in _columns("message"):
        return  # ran before as the inbox tabs' "0013"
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
