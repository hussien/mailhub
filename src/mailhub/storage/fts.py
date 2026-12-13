"""Helpers for the message_fts full-text table (rowid = message.id).

Every column is stored through ``normalize_for_index`` (domain/search_query.py), the same
normalizer queries go through, so Arabic with or without diacritics matches (SRCH-1). Snippets
are cut from the original text in ``message``/``message_body``, never from this table.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import text
from sqlalchemy.orm import Session

from mailhub.domain.search_query import normalize_for_index


def index_message(
    s: Session,
    message_id: int,
    *,
    subject: str,
    sender: str,
    recipients: str,
    body: str = "",
    attachment_names: str = "",
) -> None:
    s.execute(text("DELETE FROM message_fts WHERE rowid = :id"), {"id": message_id})
    s.execute(
        text(
            "INSERT INTO message_fts(rowid, subject, sender, recipients, body, attachment_names) "
            "VALUES (:id, :subject, :sender, :recipients, :body, :att)"
        ),
        {
            "id": message_id,
            "subject": normalize_for_index(subject),
            "sender": normalize_for_index(sender),
            "recipients": normalize_for_index(recipients),
            "body": normalize_for_index(body),
            "att": normalize_for_index(attachment_names),
        },
    )


def delete_messages(s: Session, ids: Iterable[int]) -> None:
    id_list = [int(x) for x in ids]
    for i in range(0, len(id_list), 500):
        chunk = id_list[i : i + 500]
        s.execute(
            text("DELETE FROM message_fts WHERE rowid IN (SELECT value FROM json_each(:ids))"),
            {"ids": "[" + ",".join(str(x) for x in chunk) + "]"},
        )


def delete_for_account(s: Session, account_id: int) -> None:
    s.execute(
        text(
            "DELETE FROM message_fts WHERE rowid IN (SELECT id FROM message WHERE account_id = :a)"
        ),
        {"a": account_id},
    )
