"""Repositories. Every read of account-owned data requires an AccountScope argument."""

from __future__ import annotations

import builtins
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.domain.send_safety import SendSettings
from mailhub.domain.web_mail import collects
from mailhub.storage.models import (
    Account,
    AccountGroup,
    AccountGroupMember,
    AccountKind,
    Folder,
    Message,
    Notification,
    Setting,
)

ACTIVE_SCOPE_KEY = "active_scope"
SENDING_KEY = "sending"
ACTIVITY_KEY = "activity"


# Mail accounts: the ones mailhub syncs and sends from. Web accounts (AccountKind.WEB) are not,
# but when their mail is collected (read-only copies from Outlook on the web) they are part of
# the account selection, groups, the unified list and search: see ``AccountRepo.ids``.
IS_MAIL_ACCOUNT = Account.kind != AccountKind.WEB


class AccountRepo:
    """Mail accounts. ``web()`` lists the web accounts, which are kept apart."""

    def __init__(self, session: Session) -> None:
        self.s = session

    def list(self, scope: AccountScope) -> Sequence[Account]:
        stmt = select(Account).where(scope.apply(Account.id), IS_MAIL_ACCOUNT).order_by(Account.id)
        return self.s.scalars(stmt).all()

    def ids(self) -> set[int]:
        """Accounts that can be selected: mail accounts and web accounts whose mail is
        collected."""
        out = set(self.s.scalars(select(Account.id).where(IS_MAIL_ACCOUNT)).all())
        return out | {a.id for a in self.web() if collects(dict(a.config))}

    def web(self) -> Sequence[Account]:
        """Web accounts (Outlook on the web in the desktop window), oldest first."""
        stmt = select(Account).where(Account.kind == AccountKind.WEB).order_by(Account.id)
        return self.s.scalars(stmt).all()

    def get(self, account_id: int) -> Account:
        a = self.s.get(Account, account_id)
        if a is None:
            raise NotFound(f"account {account_id} not found")
        return a

    def inbox_summary(self, scope: AccountScope) -> dict[int, InboxSummary]:
        """Unread count and newest message of each account's inbox(es), within ``scope``.

        Accounts without an inbox yet (first sync still running) get a zero summary.
        """
        out = {a.id: InboxSummary(a.id, 0, 0, "", "", None) for a in self.list(scope)}
        inbox = (Folder.role == "inbox") & Folder.gone.is_(False)
        unread_rows = self.s.execute(
            select(Message.account_id, func.count(Message.id))
            .join(Folder, Folder.id == Message.folder_id)
            .where(scope.apply(Message.account_id), inbox, Message.is_read.is_(False))
            .group_by(Message.account_id)
        ).all()
        newest_ids = (
            select(func.max(Message.id).label("mid"))
            .join(Folder, Folder.id == Message.folder_id)
            .where(scope.apply(Message.account_id), inbox)
            .group_by(Message.account_id)
            .subquery()
        )
        newest = self.s.scalars(select(Message).where(Message.id.in_(select(newest_ids.c.mid))))
        for aid, count in unread_rows:
            if aid in out:
                out[aid].unread = int(count)
        for m in newest:
            if m.account_id in out:
                summary = out[m.account_id]
                summary.newest_id, summary.newest_subject = m.id, m.subject
                summary.newest_from, summary.newest_date = m.from_addr, m.date
        return out


@dataclass
class InboxSummary:
    account_id: int
    unread: int
    newest_id: int
    newest_subject: str
    newest_from: str
    newest_date: datetime | None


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

    def get(self, group_id: int) -> tuple[AccountGroup, builtins.list[int]]:
        g = self.s.get(AccountGroup, group_id)
        if g is None:
            raise NotFound(f"group {group_id} not found")
        return g, self.members(group_id)

    def members(self, group_id: int) -> builtins.list[int]:
        ids = self.s.scalars(
            select(AccountGroupMember.account_id).where(AccountGroupMember.group_id == group_id)
        ).all()
        return sorted(ids)

    def update(
        self, group_id: int, *, name: str | None = None, account_ids: Sequence[int] | None = None
    ) -> tuple[AccountGroup, builtins.list[int]]:
        """Rename a group and/or replace its members. Same rules as ``create``."""
        g, _ = self.get(group_id)
        if name is not None:
            name = name.strip()
            if not name:
                raise ValidationError("group name is required")
            clash = self.s.scalar(
                select(AccountGroup).where(AccountGroup.name == name, AccountGroup.id != g.id)
            )
            if clash is not None:
                raise ValidationError(f"a group named {name!r} already exists")
            g.name = name
        if account_ids is not None:
            scope = AccountScope.from_iterable(account_ids)  # rejects an empty group
            missing = (scope.ids or frozenset()) - AccountRepo(self.s).ids()
            if missing:
                raise ValidationError(f"unknown accounts: {sorted(missing)}")
            self.s.execute(delete(AccountGroupMember).where(AccountGroupMember.group_id == g.id))
            for aid in sorted(scope.ids or ()):
                self.s.add(AccountGroupMember(group_id=g.id, account_id=aid))
        self.s.flush()
        return g, self.members(g.id)

    def delete(self, group_id: int) -> None:
        self.get(group_id)
        self.s.execute(delete(AccountGroup).where(AccountGroup.id == group_id))

    def containing(self, account_id: int) -> builtins.list[AccountGroup]:
        stmt = (
            select(AccountGroup)
            .join(AccountGroupMember, AccountGroupMember.group_id == AccountGroup.id)
            .where(AccountGroupMember.account_id == account_id)
            .order_by(AccountGroup.name)
        )
        return list(self.s.scalars(stmt).all())

    def delete_empty(self) -> builtins.list[str]:
        """Delete groups left without members (their last account was removed). Returns names."""
        empty = self.s.scalars(
            select(AccountGroup).where(
                ~select(AccountGroupMember.group_id)
                .where(AccountGroupMember.group_id == AccountGroup.id)
                .exists()
            )
        ).all()
        names = [g.name for g in empty]
        for g in empty:
            self.s.delete(g)
        return names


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

    def send_settings(self) -> SendSettings:
        return SendSettings.from_json(self.get(SENDING_KEY))

    def put_send_settings(self, value: SendSettings) -> None:
        self.put(SENDING_KEY, value.validated().to_json())

    def activity_settings(self) -> tuple[bool, int | None]:
        """(activity log on, weeks to keep or None for all)."""
        raw = self.get(ACTIVITY_KEY)
        if not isinstance(raw, dict):
            return True, None
        enabled = raw.get("enabled")
        keep = raw.get("keep_weeks")
        return (
            enabled if isinstance(enabled, bool) else True,
            keep if isinstance(keep, int) and keep > 0 else None,
        )

    def put_activity_settings(self, enabled: bool, keep_weeks: int | None) -> None:
        self.put(ACTIVITY_KEY, {"enabled": enabled, "keep_weeks": keep_weeks})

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

    def saved_scope_ids(self) -> frozenset[int] | None:
        """The stored selection as is (not narrowed); None means All."""
        raw = self.get(ACTIVE_SCOPE_KEY)
        if not isinstance(raw, list) or not raw:
            return None
        return frozenset(int(i) for i in raw)

    def drop_from_scope(self, account_ids: Iterable[int]) -> bool:
        """Remove accounts from the saved selection (falls back to All if none remain).

        Returns True if the selection named any of them.
        """
        saved = self.saved_scope_ids()
        gone = frozenset(account_ids)
        if saved is None or not (saved & gone):
            return False
        kept = saved - gone
        self.set_active_scope(AccountScope(kept) if kept else AccountScope.all())
        return True


SCOPE_NOTICE_KINDS = ("account.removed", "scope.narrowed")
# Send safety notices shown in the sidebar until dismissed: a send without a user action was
# refused (alert), a send is held because sending is off, a send failed.
SEND_NOTICE_KINDS = ("send.alert", "send.held", "send.failed")
PICKER_NOTICE_KINDS = (*SCOPE_NOTICE_KINDS, *SEND_NOTICE_KINDS)


class NoticeRepo:
    """User-visible notices kept in the ``notification`` table (not tied to an account)."""

    def __init__(self, session: Session) -> None:
        self.s = session

    def add(self, kind: str, message: str, now: datetime, account_id: int | None = None) -> None:
        self.s.add(Notification(account_id=account_id, kind=kind, message=message, created_at=now))

    def unread(self, kinds: Sequence[str]) -> list[Notification]:
        stmt = (
            select(Notification)
            .where(Notification.kind.in_(kinds), Notification.read.is_(False))
            .order_by(Notification.id)
        )
        return list(self.s.scalars(stmt).all())

    def dismiss(self, notice_id: int) -> None:
        n = self.s.get(Notification, notice_id)
        if n is None:
            raise NotFound(f"notice {notice_id} not found")
        n.read = True
