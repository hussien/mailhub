"""AccountService: add, configure, pause, resume, re-authenticate and remove accounts."""

from __future__ import annotations

import contextlib
import html
import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.web_mail import collect_base, collects
from mailhub.events import EventBus
from mailhub.providers.imap_smtp.config import ImapSmtpConfig, normalize_password
from mailhub.security.secrets import SecretStore, new_secret_ref
from mailhub.services.activity import ActivityLog
from mailhub.storage import fts
from mailhub.storage.models import (
    Account,
    AccountKind,
    AccountState,
    OperationStatus,
    PendingOperation,
)
from mailhub.storage.repos import AccountGroupRepo, NoticeRepo, SettingsRepo
from mailhub.sync.engine import SyncEngine

# Tests a configuration with its stored secret (a password, or an OAuth token cache).
# Returns a warning code when the account works only in part (e.g. "smtp_disabled").
ConnectionTester = Callable[[ImapSmtpConfig, str], Awaitable[str | None]]
# Tests an API account (Gmail API, Microsoft Graph): its kind, its connection settings (JSON)
# and its stored secret (an OAuth token store). Raises a MailhubError when it does not work.
ApiTester = Callable[[AccountKind, dict[str, Any], str], Awaitable[str | None]]
API_KINDS = (AccountKind.GMAIL, AccountKind.GRAPH)
_KIND_LABEL = {AccountKind.GMAIL: "Google sign-in", AccountKind.GRAPH: "Microsoft Graph"}

COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
MAX_NAME = 200
# Distinct, colour-blind-friendly hues that keep white text readable (Okabe-Ito based).
ACCOUNT_PALETTE = (
    "#3b82f6",
    "#d55e00",
    "#009e73",
    "#cc79a7",
    "#e69f00",
    "#0072b2",
    "#7c3aed",
    "#56717f",
)
MAX_SIGNATURE = 64_000  # characters, after sanitizing

# Signature allow-list: simple formatting and links. Everything else is dropped; the text of
# dropped elements is kept, except for elements whose content is never shown (script, style).
_ALLOWED_TAGS = frozenset(
    {"a", "b", "strong", "i", "em", "u", "br", "p", "div", "span", "ul", "ol", "li", "small"}
)
_VOID_TAGS = frozenset({"br"})
_DROP_CONTENT = frozenset(
    {"script", "style", "iframe", "object", "embed", "template", "noscript", "title", "head"}
)
_SAFE_SCHEMES = frozenset({"http", "https", "mailto"})


class _SignatureSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.open: list[str] = []
        self.skip = 0  # depth inside a dropped-content element

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _DROP_CONTENT:
            self.skip += 1
            return
        if self.skip or tag not in _ALLOWED_TAGS:
            return
        rendered = ""
        if tag == "a":
            href = next((v for k, v in attrs if k == "href" and v), None)
            if href is not None and _safe_href(href):
                rendered = f' href="{html.escape(href.strip(), quote=True)}" rel="noopener"'
        if tag in _VOID_TAGS:
            self.out.append(f"<{tag}>")
            return
        self.out.append(f"<{tag}{rendered}>")
        self.open.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _VOID_TAGS and not self.skip:
            self.out.append(f"<{tag}>")

    def handle_endtag(self, tag: str) -> None:
        if tag in _DROP_CONTENT:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip or tag not in self.open:
            return
        while self.open:  # close anything left open inside it, keeping the output balanced
            t = self.open.pop()
            self.out.append(f"</{t}>")
            if t == tag:
                break

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.out.append(html.escape(data, quote=False))

    def result(self) -> str:
        self.close()
        return "".join(self.out) + "".join(f"</{t}>" for t in reversed(self.open))


def _safe_href(href: str) -> bool:
    cleaned = "".join(ch for ch in href if ch.isprintable() and not ch.isspace())
    return urlsplit(cleaned).scheme.lower() in _SAFE_SCHEMES


def sanitize_signature(raw: str) -> str:
    """Reduce a signature to a small safe HTML subset: no scripts, handlers, styles or images.

    Plain text passes through (escaped); line breaks are kept as typed.
    """
    parser = _SignatureSanitizer()
    parser.feed(raw.replace("\r\n", "\n"))
    return parser.result().strip()


@dataclass(frozen=True)
class AccountView:
    """Everything the accounts page shows about one account."""

    id: int
    email: str
    display_name: str
    color: str
    signature_html: str
    notifications: bool
    state: str
    last_error: str | None
    last_error_at: datetime | None
    last_sync_at: datetime | None
    pending_operations: int
    auth: str = "password"  # "xoauth2": signs in with Microsoft; "web": a web account
    kind: str = "imap"
    web_url: str = ""
    web_collect: bool = False  # a web account whose inbox is copied (read-only)
    web_collect_supported: bool = False  # Outlook on the web: its mail can be collected

    @property
    def is_web(self) -> bool:
        return self.kind == AccountKind.WEB.value


@dataclass(frozen=True)
class AddResult:
    id: int
    warning: str | None = None


@dataclass(frozen=True)
class RemovalResult:
    email: str
    in_scope: bool
    groups: list[str]
    deleted_groups: list[str]


@dataclass(frozen=True)
class AccountStatus:
    id: int
    email: str
    state: str
    last_error: str | None
    last_error_at: datetime | None
    last_sync_at: datetime | None
    pending_operations: int


class AccountService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        secrets: SecretStore,
        engine: SyncEngine,
        clock: Clock,
        bus: EventBus,
        tester: ConnectionTester,
    ) -> None:
        self._sessions = sessions
        self._secrets = secrets
        self._engine = engine
        self._clock = clock
        self._bus = bus
        self._test = tester
        # Browser profiles (cookies) of web accounts live in ``web_profiles/<id>``. While the
        # desktop window runs it owns them and deletes a removed account's profile itself.
        self.web_profiles: Path | None = None
        self.desktop_attached = False
        self.web_loopback_http = False  # tests: a loopback http site counts as Outlook
        self.activity: ActivityLog | None = None  # set by the app
        # Sprint 5: tests API accounts before they are stored (set by the app; None: no test).
        self.api_tester: ApiTester | None = None

    def _log(self, action: str, account_id: int | None, detail: str = "", name: str = "") -> None:
        if self.activity is not None:
            self.activity.record(
                action, detail, account=name or self.activity.account_name(account_id)
            )

    def password_for(self, account: Account) -> str | None:
        return self._secrets.get(account.secret_ref)

    def suggested_color(self) -> str:
        """The colour a new account gets unless the user picks one: the first palette colour
        no existing account uses, so accounts are told apart in the unified list."""
        with self._sessions() as s:
            return self._next_color(s)

    @staticmethod
    def _next_color(s: Session) -> str:
        used = {c.lower() for c in s.scalars(select(Account.color)).all()}
        free = [c for c in ACCOUNT_PALETTE if c not in used]
        if free:
            return free[0]
        return ACCOUNT_PALETTE[len(used) % len(ACCOUNT_PALETTE)]

    async def add_imap_account(
        self,
        config: ImapSmtpConfig,
        password: str,
        *,
        display_name: str = "",
        color: str | None = None,
        start_sync: bool = True,
    ) -> int:
        """Test the connection first; on any failure nothing is stored (T-ACC-02)."""
        result = await self.add_account(
            config,
            normalize_password(config, password),
            display_name=display_name,
            color=color,
            start_sync=start_sync,
        )
        return result.id

    async def add_account(
        self,
        config: ImapSmtpConfig,
        secret: str,
        *,
        display_name: str = "",
        color: str | None = None,
        start_sync: bool = True,
    ) -> AddResult:
        """Add an IMAP/SMTP account whose secret is a password or an OAuth token cache.
        The connection is tested first; on any failure nothing is stored."""
        warning = await self._test(config, secret)
        ref = new_secret_ref()
        self._secrets.set(ref, secret)
        try:
            with self._sessions() as s, s.begin():
                a = Account(
                    kind=AccountKind.IMAP,
                    email=config.email,
                    display_name=display_name or config.email,
                    color=color or self._next_color(s),
                    config=config.to_json(),
                    secret_ref=ref,
                    state=AccountState.SYNCING,
                    created_at=self._clock.now(),
                )
                s.add(a)
                s.flush()
                account_id = a.id
        except IntegrityError as exc:
            self._secrets.delete(ref)
            raise ValidationError(f"{config.email} is already added") from exc
        except BaseException:
            self._secrets.delete(ref)
            raise
        if start_sync:
            self._engine.start(account_id)
        how = "Microsoft sign-in" if config.auth == "xoauth2" else "IMAP/SMTP"
        self._log("account_added", account_id, f"account {config.email} ({how})")
        return AddResult(account_id, warning)

    # -- API accounts (Gmail API, Microsoft Graph), Sprint 5 ----------------------------------

    async def add_api_account(
        self,
        kind: AccountKind,
        email: str,
        config: dict[str, Any],
        secret: str,
        *,
        display_name: str = "",
        color: str | None = None,
        start_sync: bool = True,
    ) -> AddResult:
        """Add a Gmail API or Graph account. ``config`` holds connection settings only (no
        tokens); ``secret`` is the serialized token store, kept in the SecretStore only
        (T-ACC-01). Tested first when an API tester is set; on failure nothing is stored."""
        if kind not in API_KINDS:
            raise ValidationError(f"not an API account kind: {kind}")
        warning = await self.api_tester(kind, config, secret) if self.api_tester else None
        ref = new_secret_ref()
        self._secrets.set(ref, secret)
        try:
            with self._sessions() as s, s.begin():
                a = Account(
                    kind=kind,
                    email=email,
                    display_name=display_name or email,
                    color=color or self._next_color(s),
                    config=dict(config),
                    secret_ref=ref,
                    state=AccountState.SYNCING,
                    created_at=self._clock.now(),
                )
                s.add(a)
                s.flush()
                account_id = a.id
        except IntegrityError as exc:
            self._secrets.delete(ref)
            raise ValidationError(f"{email} is already added") from exc
        except BaseException:
            self._secrets.delete(ref)
            raise
        if start_sync:
            self._engine.start(account_id)
        self._log("account_added", account_id, f"account {email} ({_KIND_LABEL[kind]})")
        self._bus.publish("account.added", account_id=account_id, account_kind=kind.value)
        return AddResult(account_id, warning)

    async def replace_api_credentials(
        self,
        account_id: int,
        secret: str,
        config: dict[str, Any] | None = None,
        *,
        start_sync: bool = True,
    ) -> str | None:
        """Sign an API account in again: store the new token store (and settings, if given)
        and resume from the saved cursors, without a full resync (T-ACC-05)."""
        with self._sessions() as s:
            a = self._mail(s, account_id)
            kind, ref, current = a.kind, a.secret_ref, dict(a.config)
        if kind not in API_KINDS:
            raise ValidationError("this account does not use Google or Microsoft Graph sign-in")
        new_config = dict(config) if config is not None else current
        warning = await self.api_tester(kind, new_config, secret) if self.api_tester else None
        await self._engine.stop(account_id)  # drop the provider that holds the old tokens
        self._secrets.set(ref, secret)
        with self._sessions() as s, s.begin():
            a = self._get(s, account_id)
            a.config = new_config
            a.state, a.last_error, a.last_error_at = AccountState.SYNCING, None, None
        if start_sync:
            self._engine.start(account_id)
        return warning

    def find_account(self, kind: AccountKind, email: str) -> int | None:
        """The account of this kind with this address (case-insensitive), if one exists."""
        with self._sessions() as s:
            found = s.scalar(
                select(Account.id).where(
                    Account.kind == kind, func.lower(Account.email) == email.lower()
                )
            )
            return None if found is None else int(found)

    def kind_of(self, account_id: int) -> AccountKind:
        with self._sessions() as s:
            return self._get(s, account_id).kind

    def api_config_of(self, account_id: int) -> dict[str, Any]:
        """Connection settings of an API account (no secrets)."""
        with self._sessions() as s:
            return dict(self._mail(s, account_id).config)

    def find_imap_account(self, email: str) -> int | None:
        """The IMAP account with this address (case-insensitive), if one exists."""
        with self._sessions() as s:
            found = s.scalar(
                select(Account.id).where(
                    Account.kind == AccountKind.IMAP, func.lower(Account.email) == email.lower()
                )
            )
            return None if found is None else int(found)

    def config_of(self, account_id: int) -> ImapSmtpConfig:
        with self._sessions() as s:
            return ImapSmtpConfig.from_json(dict(self._mail(s, account_id).config))

    def auth_of(self, account_id: int) -> tuple[str, str]:
        """(email, auth kind) of an account."""
        with self._sessions() as s:
            a = self._get(s, account_id)
            return a.email, str(dict(a.config).get("auth") or "password")

    async def replace_credentials(
        self, account_id: int, config: ImapSmtpConfig, secret: str, *, start_sync: bool = True
    ) -> str | None:
        """Sign an account in again with new credentials (and connection settings, e.g. when
        a password account switches to Microsoft sign-in). Tested first; the account keeps
        its mail and resumes from its saved cursors. Returns a warning code, if any."""
        with self._sessions() as s:
            ref = self._mail(s, account_id).secret_ref
        warning = await self._test(config, secret)
        await self._engine.stop(account_id)  # drop the provider that holds the old credentials
        self._secrets.set(ref, secret)
        with self._sessions() as s, s.begin():
            a = self._get(s, account_id)
            a.config = config.to_json()
            a.state, a.last_error, a.last_error_at = AccountState.SYNCING, None, None
        if start_sync:
            self._engine.start(account_id)
        return warning

    def _get(self, s: Session, account_id: int) -> Account:
        a = s.get(Account, account_id)
        if a is None:
            raise NotFound(f"account {account_id} not found")
        return a

    def _mail(self, s: Session, account_id: int) -> Account:
        a = self._get(s, account_id)
        if a.is_web:
            raise ValidationError(
                "This is a web account: it signs in inside its own window and is not synced."
            )
        return a

    def update(
        self,
        account_id: int,
        *,
        display_name: str | None = None,
        color: str | None = None,
        signature_html: str | None = None,
        notifications: bool | None = None,
    ) -> None:
        """Change display settings. The signature is sanitized before it is stored."""
        if display_name is not None and len(display_name.strip()) > MAX_NAME:
            raise ValidationError(f"the name can have at most {MAX_NAME} characters")
        if color is not None and not COLOR_RE.match(color):
            raise ValidationError("the color must look like #1a2b3c")
        clean_sig = None if signature_html is None else sanitize_signature(signature_html)
        if clean_sig is not None and len(clean_sig) > MAX_SIGNATURE:
            raise ValidationError(f"the signature can have at most {MAX_SIGNATURE} characters")
        with self._sessions() as s, s.begin():
            a = self._get(s, account_id)
            if display_name is not None:
                a.display_name = display_name.strip() or a.email
            if color is not None:
                a.color = color.lower()
            if clean_sig is not None:
                a.signature_html = clean_sig
            if notifications is not None:
                a.notifications = notifications

    async def pause(self, account_id: int) -> None:
        with self._sessions() as s, s.begin():
            self._mail(s, account_id).state = AccountState.PAUSED
        await self._engine.stop(account_id)
        self._bus.publish("sync.status", account_id=account_id, state="paused")
        self._log("account_paused", account_id, "syncing paused")

    async def resume(self, account_id: int, *, start_sync: bool = True) -> None:
        with self._sessions() as s, s.begin():
            a = self._mail(s, account_id)
            was_paused = a.state is AccountState.PAUSED
            if was_paused:
                a.state = AccountState.SYNCING
        if start_sync:
            self._engine.start(account_id)
        if was_paused:
            self._log("account_resumed", account_id, "syncing resumed")

    async def reauthenticate(
        self, account_id: int, password: str, *, start_sync: bool = True
    ) -> None:
        """Store new credentials and resume from the saved cursors (no full resync)."""
        with self._sessions() as s:
            a = self._mail(s, account_id)
            if a.kind in API_KINDS:
                raise ValidationError(
                    "This account signs in with Google or Microsoft: use its Sign in again button."
                )
            config = ImapSmtpConfig.from_json(dict(a.config))
            ref = a.secret_ref
        if config.auth != "password":
            raise ValidationError(
                "This account signs in with Microsoft: use Sign in with Microsoft again."
            )
        password = normalize_password(config, password)
        await self._test(config, password)
        self._secrets.set(ref, password)
        with self._sessions() as s, s.begin():
            a = self._get(s, account_id)
            a.state, a.last_error, a.last_error_at = AccountState.SYNCING, None, None
        await self._engine.stop(account_id)  # drops the provider built with old credentials
        if start_sync:
            self._engine.start(account_id)

    async def remove(self, account_id: int) -> RemovalResult:
        """Stop sync, then delete all local data and stored secrets (T-ACC-06, T-ACC-07).

        The account also leaves the active selection and saved groups in the same transaction
        (groups left empty are deleted), and a notice says what changed (FLT-1, T-FLT-04).
        """
        await self._engine.stop(account_id)
        with self._sessions() as s, s.begin():
            a = self._get(s, account_id)
            ref, email, name = a.secret_ref, a.email, a.display_name or a.email
            web = a.is_web
            groups_repo = AccountGroupRepo(s)
            groups = [g.name for g in groups_repo.containing(account_id)]
            fts.delete_for_account(s, account_id)
            s.execute(delete(Account).where(Account.id == account_id))
            s.flush()
            deleted_groups = groups_repo.delete_empty()
            in_scope = SettingsRepo(s).drop_from_scope([account_id])
            result = RemovalResult(email, in_scope, groups, deleted_groups)
            notice = _web_removal_notice(name) if web else _removal_notice(name, result)
            NoticeRepo(s).add("account.removed", notice, self._clock.now())
        if ref:
            with contextlib.suppress(Exception):
                self._secrets.delete(ref)
        if web and self.web_profiles is not None and not self.desktop_attached:
            # Nobody has the profile open: delete its cookies and site data now.
            shutil.rmtree(self.web_profiles / str(account_id), ignore_errors=True)
        self._bus.publish("account.removed", account_id=account_id, web=web)
        self._log("account_removed", None, f"account {email}{' (web)' if web else ''}", name)
        return result

    def overview(self) -> list[AccountView]:
        with self._sessions() as s:
            rows = s.execute(
                select(PendingOperation.account_id, func.count(PendingOperation.id))
                .where(
                    PendingOperation.status.in_([OperationStatus.QUEUED, OperationStatus.IN_FLIGHT])
                )
                .group_by(PendingOperation.account_id)
            ).all()
            pending = {int(aid): int(n) for aid, n in rows}
            return [
                AccountView(
                    a.id,
                    a.email,
                    a.display_name or a.email,
                    a.color,
                    a.signature_html,
                    a.notifications,
                    a.state.value,
                    a.last_error,
                    a.last_error_at,
                    a.last_sync_at,
                    int(pending.get(a.id, 0)),
                    "web" if a.is_web else str(dict(a.config).get("auth") or "password"),
                    a.kind.value,
                    str(dict(a.config).get("web_url", "")) if a.is_web else "",
                    a.is_web and collects(dict(a.config)),
                    a.is_web
                    and collect_base(
                        str(dict(a.config).get("web_url", "")),
                        allow_loopback_http=self.web_loopback_http,
                    )
                    is not None,
                )
                for a in s.scalars(select(Account).order_by(Account.id)).all()
            ]

    def status(self, account_id: int) -> AccountStatus:
        with self._sessions() as s:
            a = self._get(s, account_id)
            pending = len(
                s.scalars(
                    select(PendingOperation.id).where(
                        PendingOperation.account_id == account_id,
                        PendingOperation.status.in_(
                            [OperationStatus.QUEUED, OperationStatus.IN_FLIGHT]
                        ),
                    )
                ).all()
            )
            return AccountStatus(
                a.id, a.email, a.state.value, a.last_error, a.last_error_at, a.last_sync_at, pending
            )


def _web_removal_notice(name: str) -> str:
    return (
        f"{name} (Outlook on the web) was removed. Its browser data on this computer "
        "(cookies, sign-in) is deleted. Mail on the server is not touched."
    )


def _removal_notice(name: str, r: RemovalResult) -> str:
    parts = [f"{name} was removed and its mail deleted from this computer."]
    if r.in_scope:
        parts.append("It was dropped from your account selection.")
    kept = [g for g in r.groups if g not in r.deleted_groups]
    if kept:
        parts.append(f"It was taken out of the group(s): {', '.join(kept)}.")
    if r.deleted_groups:
        parts.append(f"Group(s) left empty were deleted: {', '.join(r.deleted_groups)}.")
    return " ".join(parts)
