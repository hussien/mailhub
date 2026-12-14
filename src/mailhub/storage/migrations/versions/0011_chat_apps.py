"""chat apps: the Chats tab (Teams, Zoom, Google Meet and the user's own apps)

Revision ID: 0011
Revises: 0010
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

# The built-in apps, added once. The user can remove any of them (and add it back from the
# "Add an app" form), so they are not added again on later starts.
BUILT_IN = (
    ("teams", "Microsoft Teams", "https://teams.microsoft.com/v2/", "#5b5fc7"),
    ("zoom", "Zoom", "https://app.zoom.us/wc/home", "#0b5cff"),
    ("meet", "Google Meet", "https://meet.google.com/", "#00897b"),
)


def upgrade() -> None:
    table = op.create_table(
        "chat_app",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("preset", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("url", sa.String(length=2000), nullable=False),
        sa.Column("color", sa.String(length=7), nullable=False),
        sa.Column("icon", sa.Text(), nullable=True),
        sa.Column("notifications", sa.Boolean(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    now = datetime.now(UTC).replace(tzinfo=None)  # stored as UTC, like UTCDateTime does
    op.bulk_insert(
        table,
        [
            {
                "preset": key,
                "name": name,
                "url": url,
                "color": color,
                "icon": None,
                "notifications": True,
                "position": i,
                "created_at": now,
            }
            for i, (key, name, url, color) in enumerate(BUILT_IN)
        ],
    )


def downgrade() -> None:
    op.drop_table("chat_app")
