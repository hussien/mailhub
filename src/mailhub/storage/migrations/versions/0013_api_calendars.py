"""api calendars: Google Calendar and Microsoft Graph calendars read and written via their APIs

The calendar source is a non-native enum stored as VARCHAR: "google" needs 6 characters, so
the column grows from 5 (SQLite does not enforce the length; the model and schema agree).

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
    # Changing ``source`` copies the ``calendar`` table (a batch). Dropping the old table fires
    # ON DELETE CASCADE, which deleted every event, MailHub's own calendar's included: the
    # events are kept aside and put back.
    conn = op.get_bind()
    conn.exec_driver_sql("CREATE TEMP TABLE keep_calendar_event AS SELECT * FROM calendar_event")
    with op.batch_alter_table("calendar") as batch:
        batch.alter_column(
            "source",
            existing_type=sa.String(length=5),
            type_=sa.String(length=6),
            existing_nullable=False,
        )
        batch.add_column(sa.Column("remote_id", sa.String(length=500), nullable=True))
        batch.add_column(
            sa.Column("can_write", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch.add_column(
            sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch.add_column(sa.Column("sync_token", sa.Text(), nullable=True))
        batch.add_column(sa.Column("window_end", sa.DateTime(timezone=True), nullable=True))
    conn.exec_driver_sql("DELETE FROM calendar_event")
    conn.exec_driver_sql("INSERT INTO calendar_event SELECT * FROM keep_calendar_event")
    conn.exec_driver_sql("DROP TABLE keep_calendar_event")
    # Plain ADD COLUMN: nothing refers to calendar_event, but there is no need to copy it.
    op.add_column("calendar_event", sa.Column("remote_id", sa.String(length=500), nullable=True))
    op.add_column("calendar_event", sa.Column("etag", sa.String(length=200), nullable=True))
    op.add_column("calendar_event", sa.Column("series_id", sa.String(length=500), nullable=True))


def downgrade() -> None:
    op.execute("DELETE FROM calendar WHERE source IN ('google', 'graph')")
    for column in ("series_id", "etag", "remote_id"):  # SQLite's own DROP COLUMN (3.35+)
        op.execute(f"ALTER TABLE calendar_event DROP COLUMN {column}")
    conn = op.get_bind()
    conn.exec_driver_sql("CREATE TEMP TABLE keep_calendar_event AS SELECT * FROM calendar_event")
    with op.batch_alter_table("calendar") as batch:
        batch.drop_column("window_end")
        batch.drop_column("sync_token")
        batch.drop_column("is_primary")
        batch.drop_column("can_write")
        batch.drop_column("remote_id")
        batch.alter_column(
            "source",
            existing_type=sa.String(length=6),
            type_=sa.String(length=5),
            existing_nullable=False,
        )
    conn.exec_driver_sql("DELETE FROM calendar_event")
    conn.exec_driver_sql("INSERT INTO calendar_event SELECT * FROM keep_calendar_event")
    conn.exec_driver_sql("DROP TABLE keep_calendar_event")
