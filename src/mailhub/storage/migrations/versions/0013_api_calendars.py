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
    with op.batch_alter_table("calendar_event") as batch:
        batch.add_column(sa.Column("remote_id", sa.String(length=500), nullable=True))
        batch.add_column(sa.Column("etag", sa.String(length=200), nullable=True))
        batch.add_column(sa.Column("series_id", sa.String(length=500), nullable=True))


def downgrade() -> None:
    op.execute("DELETE FROM calendar WHERE source IN ('google', 'graph')")
    with op.batch_alter_table("calendar_event") as batch:
        batch.drop_column("series_id")
        batch.drop_column("etag")
        batch.drop_column("remote_id")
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
