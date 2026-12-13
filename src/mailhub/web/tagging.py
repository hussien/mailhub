"""Tag helpers shared by the inbox, reader and tags pages (Sprint 3, tags group).

Kept apart from ``web/pages/tags.py`` so the reader and inbox pages can use them without an
import cycle (the tags pages re-render the reader).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import Request

from mailhub.domain.errors import MailhubError, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.domain.tags import union_tags
from mailhub.services.tags import TagService

TAGS_CHANGED = "tags-changed"  # HX-Trigger: lists, sidebar and reader reload their tags
TAG_COUNTS_CHANGED = "tag-counts-changed"  # only the sidebar counts (the list re-rendered)


def tag_service(request: Request) -> TagService:
    mh = request.app.state.mh
    return TagService(mh.sessions, mh.clock, mh.bus, mh.activity)


def reader_tag_context(
    request: Request, message_id: int, thread_ids: Sequence[int]
) -> dict[str, Any]:
    """Chips for the reader: this message's own tags, each conversation message's tags, and
    the conversation's aggregate (the union, shown lighter), plus all tags for the picker."""
    svc = tag_service(request)
    ids = [message_id, *thread_ids]
    found = svc.tags_for(ids)
    own = found.get(message_id, [])
    return {
        "tags_own": own,
        "tags_own_ids": {t.id for t in own},
        "tags_by_message": found,
        "tags_aggregate": union_tags(found.get(i, []) for i in thread_ids) if thread_ids else [],
        "tags_all": svc.list_tags(AccountScope.all()),
    }


def _tag_id(svc: TagService, action: str, form: Mapping[str, str]) -> int:
    new_name = (form.get("new_tag") or "").strip()
    if action == "tag" and new_name:
        return svc.create_or_get(new_name).id
    raw = (form.get("tag_id") or "").strip()
    if not raw:
        raise ValidationError("Choose a tag first.")
    try:
        return int(raw)
    except ValueError as exc:
        raise ValidationError("Choose a tag first.") from exc


def bulk_tag(
    request: Request, ids: Sequence[int], action: str, form: Mapping[str, str]
) -> tuple[str | None, list[str]]:
    """Inbox bulk toolbar ``tag``/``untag``. Returns (notice, errors) for the list header."""
    svc = tag_service(request)
    try:
        tag_id = _tag_id(svc, action, form)
        result = svc.bulk(ids, action, tag_id)
        name = svc.get(tag_id).name
    except MailhubError as exc:
        return None, [str(exc)]
    n = len(result.applied)
    noun = f"{n} message{'s' if n != 1 else ''}"
    notice = f"Tagged {noun} “{name}”." if action == "tag" else f"Removed “{name}” from {noun}."
    errors = [f"{len(result.missing)} selected messages no longer exist."] if result.missing else []
    return notice, errors
