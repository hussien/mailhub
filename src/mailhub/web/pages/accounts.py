"""Accounts pages (Sprint 2, agent C): account picker, saved groups, the accounts settings
page with live sync status, and the unread counts that drive desktop notifications.

Routes live under ``/ui/accounts``. Forms are posted by HTMX as
``application/x-www-form-urlencoded``; they are parsed here with the standard library so the
app needs no multipart dependency.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.orm import Session

from mailhub.domain.errors import MailhubError, NotFound, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.domain.web_accounts import WEB_PRESETS
from mailhub.domain.web_mail import collects
from mailhub.providers.imap_smtp.config import ImapSmtpConfig
from mailhub.services.accounts import AccountService, AccountView
from mailhub.storage.repos import (
    PICKER_NOTICE_KINDS,
    AccountGroupRepo,
    AccountRepo,
    NoticeRepo,
    SettingsRepo,
)
from mailhub.web.deps import DbSession
from mailhub.web.pages.google import landing_context as google_landing
from mailhub.web.pages.microsoft import landing_context
from mailhub.web.templating import render

router = APIRouter()

STATE_LABELS = {
    "syncing": "Syncing",
    "idle": "Idle",
    "paused": "Paused",
    "needs_reauth": "Needs re-auth",
    "error": "Error",
}
EMPTY_SCOPE_NOTICE = "At least one account must be selected, so all accounts are shown."
NARROWED_NOTICE = "An account in your selection no longer exists; the selection was updated."

# Connection presets for the add-account form (password sign-in). Microsoft accounts that need
# OAuth use Sign in with Microsoft (``web/pages/microsoft.py``) instead.
PRESETS: dict[str, dict[str, Any]] = {
    "gmail": {
        "label": "Gmail (IMAP, app password)",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_security": "ssl",
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "smtp_security": "ssl",
    },
    "outlook": {
        "label": "Outlook.com / Microsoft 365 (password; most need Sign in with Microsoft)",
        "imap_host": "outlook.office365.com",
        "imap_port": 993,
        "imap_security": "ssl",
        "smtp_host": "smtp.office365.com",
        "smtp_port": 587,
        "smtp_security": "starttls",
    },
    "custom": {"label": "Other (custom server)"},
}
SECURITY = ("ssl", "starttls", "none")


# -- helpers ---------------------------------------------------------------------------------


async def _form(request: Request) -> dict[str, list[str]]:
    body = (await request.body()).decode("utf-8", errors="replace")
    return parse_qs(body, keep_blank_values=True)


def _one(form: Mapping[str, list[str]], key: str, default: str = "") -> str:
    values = form.get(key)
    return values[0] if values else default


def _svc(request: Request) -> AccountService:
    service: AccountService = request.app.state.mh.accounts
    return service


def _trigger(response: Response, *events: str) -> Response:
    response.headers["HX-Trigger"] = json.dumps(dict.fromkeys(events, True))
    return response


def _view(request: Request, account_id: int) -> AccountView:
    for a in _svc(request).overview():
        if a.id == account_id:
            return a
    raise NotFound(f"account {account_id} not found")


def _picker_context(
    request: Request, db: Session, notice: str | None = None, web_open: int | None = None
) -> dict[str, Any]:
    accounts = AccountRepo(db).list(AccountScope.all())
    settings = SettingsRepo(db)
    scope, narrowed = settings.active_scope()
    if narrowed:  # persist the narrowed selection so the notice shows once
        settings.set_active_scope(scope)
        notice = notice or NARROWED_NOTICE
    web_accounts = AccountRepo(db).web()
    collecting = {w.id for w in web_accounts if collects(dict(w.config))}
    all_ids = {a.id for a in accounts} | collecting
    selected = all_ids if scope.ids is None else set(scope.ids)
    summary = AccountRepo(db).inbox_summary(AccountScope.all())
    groups = [
        {"id": g.id, "name": g.name, "ids": ids, "active": set(ids) == selected}
        for g, ids in AccountGroupRepo(db).list()
    ]
    return {
        "accounts": accounts,
        "selected": selected,
        "scope_all": scope.is_all,
        "groups": groups,
        "unread": {aid: s.unread for aid, s in summary.items()},
        "notice": notice,
        "notices": NoticeRepo(db).unread(PICKER_NOTICE_KINDS),
        "state_labels": STATE_LABELS,
        "web_accounts": web_accounts,
        "web_collecting": collecting,
        "web_unread": {w.id: request.app.state.mh.web.badge(w.id) for w in web_accounts},
        "web_open": web_open,
    }


def _picker(
    request: Request,
    db: Session,
    notice: str | None = None,
    *,
    changed: bool = False,
    web_open: int | None = None,
) -> Response:
    ctx = _picker_context(request, db, notice, web_open)
    response = render(request, "accounts/picker.html", ctx)
    return _trigger(response, "scope-changed") if changed else response


def _card(
    request: Request,
    account_id: int,
    *,
    message: str | None = None,
    error: str | None = None,
) -> HTMLResponse:
    ctx = {
        "a": _view(request, account_id),
        "message": message,
        "error": error,
        "state_labels": STATE_LABELS,
    }
    return render(request, "accounts/card.html", ctx)


def _set_scope(db: Session, ids: set[int]) -> str | None:
    """Save the selection. Unknown ids are ignored; nothing left (or everything) means All."""
    existing = AccountRepo(db).ids()
    ids &= existing
    notice = None
    if not ids:
        notice = EMPTY_SCOPE_NOTICE if existing else None
        scope = AccountScope.all()
    elif ids == existing:
        scope = AccountScope.all()
    else:
        scope = AccountScope.from_iterable(ids)
    SettingsRepo(db).set_active_scope(scope)
    return notice


def _int_list(values: list[str]) -> set[int]:
    out: set[int] = set()
    for v in values:
        try:
            out.add(int(v))
        except ValueError as exc:
            raise ValidationError(f"invalid account id: {v!r}") from exc
    return out


# -- account picker and groups ---------------------------------------------------------------


@router.get("/ui/accounts/picker", response_class=HTMLResponse)
def picker(
    request: Request, db: DbSession, changed: bool = False, web_open: int | None = None
) -> Response:
    """The sidebar picker. ``changed=1`` (a reload after an account change) also tells the
    page that the scope may have changed. ``web_open`` marks the web account being shown."""
    return _picker(request, db, changed=changed, web_open=web_open)


@router.post("/ui/accounts/scope", response_class=HTMLResponse)
async def set_scope(request: Request, db: DbSession) -> Response:
    form = await _form(request)
    if _one(form, "all") == "1":
        SettingsRepo(db).set_active_scope(AccountScope.all())
        notice = None
    else:
        notice = _set_scope(db, _int_list(form.get("account_id", [])))
    return _picker(request, db, notice, changed=True)


@router.post("/ui/accounts/groups", response_class=HTMLResponse)
async def save_group(request: Request, db: DbSession) -> Response:
    """Save the current selection as a named group."""
    form = await _form(request)
    scope, _ = SettingsRepo(db).active_scope()
    ids = sorted(AccountRepo(db).ids()) if scope.ids is None else sorted(scope.ids)
    if not ids:
        raise ValidationError("add an account before saving a group")
    AccountGroupRepo(db).create(_one(form, "name"), ids)
    return _picker(request, db)


@router.post("/ui/accounts/groups/{group_id}/apply", response_class=HTMLResponse)
def apply_group(group_id: int, request: Request, db: DbSession) -> Response:
    _, ids = AccountGroupRepo(db).get(group_id)
    notice = _set_scope(db, set(ids))
    return _picker(request, db, notice, changed=True)


@router.patch("/ui/accounts/groups/{group_id}", response_class=HTMLResponse)
async def rename_group(group_id: int, request: Request, db: DbSession) -> Response:
    form = await _form(request)
    AccountGroupRepo(db).update(group_id, name=_one(form, "name"))
    return _picker(request, db)


@router.delete("/ui/accounts/groups/{group_id}", response_class=HTMLResponse)
def delete_group(group_id: int, request: Request, db: DbSession) -> Response:
    AccountGroupRepo(db).delete(group_id)
    return _picker(request, db)


@router.post("/ui/accounts/notices/{notice_id}/dismiss", response_class=HTMLResponse)
def dismiss_notice(notice_id: int, request: Request, db: DbSession) -> Response:
    NoticeRepo(db).dismiss(notice_id)
    return _picker(request, db)


@router.get("/ui/accounts/unread-counts")
def unread_counts(request: Request, db: DbSession) -> JSONResponse:
    """Per-account unread inbox count and newest message, for badges and notifications."""
    accounts = AccountRepo(db).list(AccountScope.all())
    summary = AccountRepo(db).inbox_summary(AccountScope.all())
    body = {
        "accounts": [
            {
                "id": a.id,
                "name": a.display_name or a.email,
                "color": a.color,
                "notifications": a.notifications,
                "synced": a.last_sync_at is not None,
                "unread": summary[a.id].unread,
                "newest_id": summary[a.id].newest_id,
                "newest_subject": summary[a.id].newest_subject,
                "newest_from": summary[a.id].newest_from,
            }
            for a in accounts
        ],
        # Web accounts: badge only (their notifications arrive as SSE web.notification).
        "web": [
            {"id": w.id, "unread": request.app.state.mh.web.badge(w.id)}
            for w in AccountRepo(db).web()
        ],
    }
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


# -- accounts settings page ------------------------------------------------------------------


@router.get("/ui/accounts", response_class=HTMLResponse)
def accounts_page(
    request: Request,
    ms_added: int | None = None,
    ms_reauth: int | None = None,
    smtp: str | None = None,
    ms_problem: str | None = None,
    g_added: int | None = None,
    g_reauth: int | None = None,
    g_problem: str | None = None,
) -> HTMLResponse:
    accounts = _svc(request).overview()
    ctx = {
        **google_landing(
            request,
            g_added=g_added,
            g_reauth=g_reauth,
            g_problem=g_problem,
            emails={a.id: a.email for a in accounts},
        ),
        **landing_context(
            request,
            ms_added=ms_added,
            ms_reauth=ms_reauth,
            smtp=smtp,
            ms_problem=ms_problem,
            emails={a.id: a.email for a in accounts},
        ),
        "accounts": accounts,
        "state_labels": STATE_LABELS,
        "presets": PRESETS,
        "form": {},
        "security": SECURITY,
        "suggested_color": _svc(request).suggested_color(),
        "web_presets": WEB_PRESETS,
        "web_form": {},
    }
    return render(request, "accounts/page.html", ctx)


@router.get("/ui/accounts/list", response_class=HTMLResponse)
def accounts_list(request: Request) -> HTMLResponse:
    ctx = {"accounts": _svc(request).overview(), "state_labels": STATE_LABELS}
    return render(request, "accounts/list.html", ctx)


@router.get("/ui/accounts/{account_id}/status", response_class=HTMLResponse)
def account_status(account_id: int, request: Request) -> Response:
    try:
        view = _view(request, account_id)
    except NotFound:
        return HTMLResponse("")  # removed meanwhile: the status block just disappears
    return render(request, "accounts/status.html", {"a": view, "state_labels": STATE_LABELS})


@router.post("/ui/accounts/{account_id}/settings", response_class=HTMLResponse)
async def save_settings(account_id: int, request: Request) -> Response:
    form = await _form(request)
    try:
        _svc(request).update(
            account_id,
            display_name=_one(form, "display_name"),
            color=_one(form, "color") or None,
            # Web accounts have no signature field: leave the stored one alone.
            signature_html=None if _view(request, account_id).is_web else _one(form, "signature"),
            notifications=_one(form, "notifications") == "1",
        )
    except ValidationError as exc:
        return _card(request, account_id, error=str(exc))
    return _trigger(_card(request, account_id, message="Saved."), "accounts-changed")


async def _action(
    request: Request, account_id: int, action: Literal["pause", "resume"]
) -> Response:
    svc = _svc(request)
    await (svc.pause(account_id) if action == "pause" else svc.resume(account_id))
    return _trigger(_card(request, account_id), "accounts-changed")


@router.post("/ui/accounts/{account_id}/sending", response_class=HTMLResponse)
async def set_sending(account_id: int, request: Request) -> Response:
    """Turn sending off (read-only for sending) or on again for one account."""
    disabled = _one(await _form(request), "disabled") == "1"
    request.app.state.mh.send_safety.set_account_disabled(account_id, disabled)
    msg = (
        "Saved. Queued messages of this account wait until sending is on again."
        if disabled
        else "Saved. Waiting messages go out now."
    )
    ctx = {"a": _view(request, account_id), "sending_message": msg}
    return render(request, "accounts/_sending.html", ctx)


@router.post("/ui/accounts/{account_id}/pause", response_class=HTMLResponse)
async def pause(account_id: int, request: Request) -> Response:
    return await _action(request, account_id, "pause")


@router.post("/ui/accounts/{account_id}/resume", response_class=HTMLResponse)
async def resume(account_id: int, request: Request) -> Response:
    return await _action(request, account_id, "resume")


@router.post("/ui/accounts/{account_id}/reauth", response_class=HTMLResponse)
async def reauth(account_id: int, request: Request) -> Response:
    form = await _form(request)
    password = _one(form, "password")
    if not password:
        return _card(request, account_id, error="Enter the password.")
    try:
        await _svc(request).reauthenticate(account_id, password)
    except ValidationError as exc:
        return _card(request, account_id, error=str(exc))
    return _trigger(_card(request, account_id, message="Signed in again."), "accounts-changed")


@router.delete("/ui/accounts/{account_id}", response_class=HTMLResponse)
async def remove(account_id: int, request: Request) -> Response:
    await _svc(request).remove(account_id)
    return _trigger(HTMLResponse(""), "accounts-changed")


@router.post("/ui/accounts/add", response_class=HTMLResponse)
async def add_account(request: Request) -> Response:
    """Add an IMAP/SMTP account. The connection is tested first; its error is shown inline."""
    form = {k: v[0] for k, v in (await _form(request)).items() if v}
    ctx: dict[str, Any] = {
        "presets": PRESETS,
        "form": form,
        "security": SECURITY,
        "suggested_color": _svc(request).suggested_color(),
    }
    try:
        cfg = _config_from_form(form)
        password = form.get("password", "")
        if not password:
            raise ValidationError("Enter the password (for Gmail, an app password).")
        color = form.get("color") or None
        await _svc(request).add_imap_account(
            cfg, password, display_name=form.get("display_name", "").strip(), color=color
        )
    except MailhubError as exc:
        ctx["error"] = str(exc)
        return render(request, "accounts/add_form.html", ctx)
    ctx.update(form={}, added=cfg.email, suggested_color=_svc(request).suggested_color())
    return _trigger(render(request, "accounts/add_form.html", ctx), "account-added")


def _config_from_form(form: Mapping[str, str]) -> ImapSmtpConfig:
    email = form.get("email", "").strip()
    if "@" not in email or len(email) > 320:
        raise ValidationError("Enter a valid email address.")
    imap_host, smtp_host = form.get("imap_host", "").strip(), form.get("smtp_host", "").strip()
    if not imap_host or not smtp_host:
        raise ValidationError("Enter the IMAP and SMTP server names.")
    try:
        imap_port, smtp_port = int(form.get("imap_port", "")), int(form.get("smtp_port", ""))
    except ValueError as exc:
        raise ValidationError("Ports must be numbers.") from exc
    if not (0 < imap_port < 65536 and 0 < smtp_port < 65536):
        raise ValidationError("Ports must be between 1 and 65535.")
    imap_sec, smtp_sec = form.get("imap_security", "ssl"), form.get("smtp_security", "ssl")
    if imap_sec not in SECURITY or smtp_sec not in SECURITY:
        raise ValidationError("Unknown connection security.")
    return ImapSmtpConfig(
        email=email,
        username=form.get("username", "").strip() or email,
        imap_host=imap_host,
        imap_port=imap_port,
        imap_security=imap_sec,  # type: ignore[arg-type]
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_security=smtp_sec,  # type: ignore[arg-type]
    )
