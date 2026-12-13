"""Tags JSON API under /api/v1 (Sprint 3, TAG-1..3).

* ``GET /tags?accounts=``: every tag with ``count`` (messages in the scope) and ``usage``
  (messages in all accounts: what a delete would touch).
* ``POST /tags``, ``GET/PATCH/DELETE /tags/{id}``. A tag in use is deleted only with
  ``?confirm=<usage>``: without it the answer is 409 and names the count.
* ``PUT/DELETE /messages/{id}/tags/{tag_id}``: one message row only (TAG-2).
* ``GET /tags/palette``: the suggested colours.

Bulk tagging is ``POST /messages/bulk`` with ``action=tag|untag`` and ``tag_id``. Tags are local
only: no outbox operation is created.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field

from mailhub.domain.scope import AccountScope
from mailhub.domain.tags import MAX_NAME, PALETTE, TagSummary
from mailhub.services.tags import TagService
from mailhub.web.api.messages import TagChipOut, resolve_scope
from mailhub.web.deps import DbSession

router = APIRouter()


def tag_service(request: Request) -> TagService:
    mh = request.app.state.mh
    return TagService(mh.sessions, mh.clock, mh.bus, mh.activity)


class TagOut(BaseModel):
    id: int
    name: str
    color: str
    text_color: str
    count: int  # messages in the requested scope
    usage: int  # messages in all accounts

    @classmethod
    def of(cls, t: TagSummary, usage: int) -> TagOut:
        return cls(
            id=t.id,
            name=t.name,
            color=t.color,
            text_color=t.text_color,
            count=t.count,
            usage=usage,
        )


class TagIn(BaseModel):
    name: str = Field(max_length=MAX_NAME * 4)
    color: str | None = None


class TagPatch(BaseModel):
    name: str | None = Field(default=None, max_length=MAX_NAME * 4)
    color: str | None = None


class TagDeleted(BaseModel):
    id: int
    name: str
    removed_from: int


class PaletteColor(BaseModel):
    color: str
    name: str


class MessageTagsOut(BaseModel):
    message_id: int
    tags: list[TagChipOut]


def _out(svc: TagService, tag_id: int, scope: AccountScope) -> TagOut:
    return TagOut.of(svc.get(tag_id, scope), svc.usage(tag_id))


@router.get("/tags/palette")
def palette() -> list[PaletteColor]:
    return [PaletteColor(color=c, name=n) for c, n in PALETTE]


@router.get("/tags")
def list_tags(
    request: Request, db: DbSession, accounts: Annotated[str | None, Query()] = None
) -> list[TagOut]:
    svc = tag_service(request)
    scoped = svc.list_tags(resolve_scope(db, accounts))
    usage = {t.id: t.count for t in svc.list_tags(AccountScope.all())}
    return [TagOut.of(t, usage.get(t.id, 0)) for t in scoped]


@router.post("/tags", status_code=201)
def create_tag(body: TagIn, request: Request, db: DbSession) -> TagOut:
    svc = tag_service(request)
    t = svc.create(body.name, body.color)
    return _out(svc, t.id, resolve_scope(db, None))


@router.get("/tags/{tag_id}")
def get_tag(
    tag_id: int, request: Request, db: DbSession, accounts: Annotated[str | None, Query()] = None
) -> TagOut:
    return _out(tag_service(request), tag_id, resolve_scope(db, accounts))


@router.patch("/tags/{tag_id}")
def patch_tag(tag_id: int, body: TagPatch, request: Request, db: DbSession) -> TagOut:
    svc = tag_service(request)
    svc.update(tag_id, name=body.name, color=body.color)
    return _out(svc, tag_id, resolve_scope(db, None))


@router.delete("/tags/{tag_id}")
def delete_tag(
    tag_id: int, request: Request, confirm: Annotated[int | None, Query(ge=0)] = None
) -> TagDeleted:
    svc = tag_service(request)
    name = svc.get(tag_id).name
    n = svc.delete(tag_id, confirm_usage=confirm)
    return TagDeleted(id=tag_id, name=name, removed_from=n)


def _message_tags(svc: TagService, message_id: int) -> MessageTagsOut:
    tags = svc.tags_for([message_id])[message_id]
    return MessageTagsOut(message_id=message_id, tags=[TagChipOut.of(t) for t in tags])


@router.put("/messages/{message_id}/tags/{tag_id}")
def put_message_tag(message_id: int, tag_id: int, request: Request) -> MessageTagsOut:
    svc = tag_service(request)
    svc.tag_messages([message_id], tag_id, strict=True)
    return _message_tags(svc, message_id)


@router.delete("/messages/{message_id}/tags/{tag_id}", status_code=204)
def delete_message_tag(message_id: int, tag_id: int, request: Request) -> Response:
    svc = tag_service(request)
    svc.untag([message_id], tag_id, strict=True)
    return Response(status_code=204)
