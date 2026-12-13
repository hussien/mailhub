"""web mail: read-only copies of Outlook on the web messages

Revision ID: 0009
Revises: 0008

If another branch also adds a 0009, renumber this one on merge so the history stays one line.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("message") as b:
        b.add_column(sa.Column("web_open_id", sa.String(length=500), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("message") as b:
        b.drop_column("web_open_id")
