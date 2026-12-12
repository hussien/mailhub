"""Repositories. Every read of account-owned data requires an AccountScope argument."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from mailhub.domain.errors import ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.storage.models import Account, AccountGroup, AccountGroupMember, Setting

ACTIVE_SCOPE_KEY = "active_scope"


class AccountRepo:
    def __init__(self, session: Session) -> None:
        self.s = session

    def list(self, scope: AccountScope) -> Sequence[Account]:
        stmt = select(Account).where(scope.apply(Account.id)).order_by(Account.id)
        return self.s.scalars(stmt).all()

    def ids(self) -> set[int]:
        return set(self.s.scalars(select(Account.id)).all())


class AccountGroupRepo:
    def __init__(self, session: Session) -> None:
        self.s = session

    def create(self, name: str, account_ids: Sequence[int]) -> AccountGroup:
        name = name.strip()
        if not name:
            raise ValidationError("group name is required")
        scope = AccountScope.from_iterable(account_ids)  # rejects an empty group
        existing = AccountRepo(self.s).ids()
        missing = (scope.ids or frozenset()) - existing
        if missing:
            raise ValidationError(f"unknown accounts: {sorted(missing)}")
        if self.s.scalar(select(AccountGroup).where(AccountGroup.name == name)):
            raise ValidationError(f"a group named {name!r} already exists")
        group = AccountGroup(name=name)
        self.s.add(group)
        self.s.flush()
        for aid in sorted(scope.ids or ()):
            self.s.add(AccountGroupMember(group_id=group.id, account_id=aid))
        return group

    def list(self) -> list[tuple[AccountGroup, list[int]]]:
        groups = self.s.scalars(select(AccountGroup).order_by(AccountGroup.name)).all()
        out = []
        for g in groups:
            ids = self.s.scalars(
                select(AccountGroupMember.account_id).where(AccountGroupMember.group_id == g.id)
            ).all()
            out.append((g, sorted(ids)))
        return out

    def delete(self, group_id: int) -> None:
        self.s.execute(delete(AccountGroup).where(AccountGroup.id == group_id))


class SettingsRepo:
    def __init__(self, session: Session) -> None:
        self.s = session

    def get(self, key: str, default: object = None) -> object:
        row = self.s.get(Setting, key)
        return default if row is None else row.value

    def put(self, key: str, value: object) -> None:
        row = self.s.get(Setting, key)
        if row is None:
            self.s.add(Setting(key=key, value=value))
        else:
            row.value = value

    def active_scope(self) -> tuple[AccountScope, bool]:
        """Saved scope, narrowed to accounts that still exist. Second value: it was narrowed."""
        raw = self.get(ACTIVE_SCOPE_KEY)
        if not isinstance(raw, list) or not raw:
            return AccountScope.all(), False
        saved = AccountScope.from_iterable(int(i) for i in raw)
        narrowed = saved.restrict_to(AccountRepo(self.s).ids())
        return narrowed, narrowed != saved

    def set_active_scope(self, scope: AccountScope) -> None:
        self.put(ACTIVE_SCOPE_KEY, None if scope.ids is None else sorted(scope.ids))
