"""rebuild message_fts with the search normalizer (Arabic diacritics, alef forms, NFKC)

Rows indexed before this revision hold raw text, where unicode61 splits Arabic words at every
diacritic. This rewrites every row from ``message`` and ``message_body`` through the same
``normalize_for_index`` that ``storage/fts.py`` uses from now on. Hand-written: FTS5 tables are
outside autogenerate. Downgrade keeps the normalized rows (they stay searchable).

Revision ID: 0005
Revises: 0004
"""

from __future__ import annotations

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

from mailhub.domain.mime import html_to_text
from mailhub.domain.search_query import normalize_for_index

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

BATCH = 500


def _names(raw: Any) -> str:
    try:
        items = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except ValueError:
        return ""
    return " ".join(
        str(a.get("filename") or "")
        for a in items
        if isinstance(a, dict) and not a.get("inline") and a.get("filename")
    )


def upgrade() -> None:
    conn = op.get_bind()
    last = 0
    while True:
        rows = conn.execute(
            sa.text(
                "SELECT m.id, m.subject, m.from_addr, m.to_addrs, m.cc_addrs, "
                "b.text, b.html, b.attachments, b.message_id IS NOT NULL "
                "FROM message m LEFT JOIN message_body b ON b.message_id = m.id "
                "WHERE m.id > :last ORDER BY m.id LIMIT :n"
            ),
            {"last": last, "n": BATCH},
        ).all()
        if not rows:
            break
        for mid, subject, sender, to, cc, text, html, atts, has_body in rows:
            body = (text or html_to_text(html or "")) if has_body else ""
            conn.execute(sa.text("DELETE FROM message_fts WHERE rowid = :id"), {"id": mid})
            conn.execute(
                sa.text(
                    "INSERT INTO message_fts(rowid, subject, sender, recipients, body, "
                    "attachment_names) VALUES (:id, :s, :f, :r, :b, :a)"
                ),
                {
                    "id": mid,
                    "s": normalize_for_index(subject or ""),
                    "f": normalize_for_index(sender or ""),
                    "r": normalize_for_index(f"{to or ''} {cc or ''}".strip()),
                    "b": normalize_for_index(body),
                    "a": normalize_for_index(_names(atts) if has_body else ""),
                },
            )
        last = rows[-1][0]


def downgrade() -> None:
    pass
