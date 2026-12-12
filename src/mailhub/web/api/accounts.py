"""Account, account-group and active-scope endpoints (Sprint 0 subset)."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, Field

from mailhub.domain.errors import ValidationError
from mailhub.domain.scope import AccountScope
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
