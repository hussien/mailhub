"""Account, account-group, unread-count and active-scope endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from mailhub.domain.errors import ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.providers.imap_smtp.config import ImapSmtpConfig
from mailhub.storage.repos import AccountGroupRepo, AccountRepo, SettingsRepo
from mailhub.web.deps import DbSession, Scope

router = APIRouter()


class AccountOut(BaseModel):
    id: int
    kind: str
    email: str
    display_name: str
    color: str
    state: str


class GroupIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    account_ids: list[int]


class GroupPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    account_ids: list[int] | None = None


class GroupOut(BaseModel):
    id: int
    name: str
    account_ids: list[int]


class ScopeIn(BaseModel):
    account_ids: list[int] | None = Field(
        description="null means all accounts; an empty list is rejected"
    )


class ScopeOut(BaseModel):
    accounts: str
    narrowed: bool = False


@router.get("/accounts")
def list_accounts(db: DbSession, scope: Scope) -> list[AccountOut]:
    return [
        AccountOut(
            id=a.id,
            kind=a.kind.value,
            email=a.email,
            display_name=a.display_name,
            color=a.color,
            state=a.state.value,
        )
        for a in AccountRepo(db).list(scope)
    ]


@router.get("/account-groups")
def list_groups(db: DbSession) -> list[GroupOut]:
    return [
        GroupOut(id=g.id, name=g.name, account_ids=ids) for g, ids in AccountGroupRepo(db).list()
    ]


@router.post("/account-groups", status_code=201)
def create_group(body: GroupIn, db: DbSession) -> GroupOut:
    g = AccountGroupRepo(db).create(body.name, body.account_ids)
    return GroupOut(id=g.id, name=g.name, account_ids=sorted(set(body.account_ids)))


@router.patch("/account-groups/{group_id}")
def update_group(group_id: int, body: GroupPatch, db: DbSession) -> GroupOut:
    g, ids = AccountGroupRepo(db).update(group_id, name=body.name, account_ids=body.account_ids)
    return GroupOut(id=g.id, name=g.name, account_ids=ids)


@router.delete("/account-groups/{group_id}", status_code=204)
def delete_group(group_id: int, db: DbSession) -> None:
    AccountGroupRepo(db).delete(group_id)


class UnreadOut(BaseModel):
    account_id: int
    unread: int


@router.get("/accounts/unread-counts")
def unread_counts(db: DbSession, scope: Scope) -> list[UnreadOut]:
    """Unread inbox messages per account in ``accounts=`` (default: all)."""
    return [
        UnreadOut(account_id=aid, unread=s.unread)
        for aid, s in sorted(AccountRepo(db).inbox_summary(scope).items())
    ]


@router.get("/scope")
def get_scope(db: DbSession) -> ScopeOut:
    scope, narrowed = SettingsRepo(db).active_scope()
    return ScopeOut(accounts=scope.to_param(), narrowed=narrowed)


@router.put("/scope")
def put_scope(body: ScopeIn, db: DbSession) -> ScopeOut:
    if body.account_ids is None:
        scope = AccountScope.all()
    else:
        scope = AccountScope.from_iterable(body.account_ids)  # empty -> EmptyScopeError (400)
        unknown = (scope.ids or frozenset()) - AccountRepo(db).ids()
        if unknown:
            raise ValidationError(f"unknown accounts: {sorted(unknown)}")
    SettingsRepo(db).set_active_scope(scope)
    return ScopeOut(accounts=scope.to_param())


class ImapAccountIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)
    display_name: str = ""
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    imap_host: str
    imap_port: int = 993
    imap_security: Literal["ssl", "starttls", "none"] = "ssl"
    smtp_host: str
    smtp_port: int = 465
    smtp_security: Literal["ssl", "starttls", "none"] = "ssl"


class AccountPatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=200)
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    signature_html: str | None = Field(default=None, max_length=200_000)
    notifications: bool | None = None


class ReauthIn(BaseModel):
    password: str = Field(min_length=1)


class StatusOut(BaseModel):
    id: int
    email: str
    state: str
    last_error: str | None
    last_error_at: datetime | None
    last_sync_at: datetime | None
    pending_operations: int


@router.post("/accounts/imap", status_code=201)
async def add_imap(body: ImapAccountIn, request: Request) -> dict[str, int]:
    cfg = ImapSmtpConfig(
        email=body.email,
        username=body.username,
        imap_host=body.imap_host,
        imap_port=body.imap_port,
        imap_security=body.imap_security,
        smtp_host=body.smtp_host,
        smtp_port=body.smtp_port,
        smtp_security=body.smtp_security,
    )
    svc = request.app.state.mh.accounts
    account_id = await svc.add_imap_account(
        cfg, body.password, display_name=body.display_name, color=body.color
    )
    return {"id": account_id}


@router.patch("/accounts/{account_id}", status_code=204)
def update_account(account_id: int, body: AccountPatch, request: Request) -> None:
    """Edit name, color, signature (sanitized) and notifications (T-ACC-03, MAIL-6)."""
    request.app.state.mh.accounts.update(
        account_id,
        display_name=body.display_name,
        color=body.color,
        signature_html=body.signature_html,
        notifications=body.notifications,
    )


@router.post("/accounts/{account_id}/pause", status_code=204)
async def pause(account_id: int, request: Request) -> None:
    await request.app.state.mh.accounts.pause(account_id)


@router.post("/accounts/{account_id}/resume", status_code=204)
async def resume(account_id: int, request: Request) -> None:
    await request.app.state.mh.accounts.resume(account_id)


@router.post("/accounts/{account_id}/reauth", status_code=204)
async def reauth(account_id: int, body: ReauthIn, request: Request) -> None:
    await request.app.state.mh.accounts.reauthenticate(account_id, body.password)


@router.delete("/accounts/{account_id}", status_code=204)
async def remove(account_id: int, request: Request) -> None:
    await request.app.state.mh.accounts.remove(account_id)


@router.get("/accounts/{account_id}/status")
def status(account_id: int, request: Request) -> StatusOut:
    st = request.app.state.mh.accounts.status(account_id)
    return StatusOut(**st.__dict__)
