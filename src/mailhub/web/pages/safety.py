"""Settings pages of send safety and the activity log.

* ``/ui/settings/sending``: undo delay, confirm-before-sending checks, sending disabled
  (all accounts, and each account).
* ``/ui/settings/sent-audit``: every send attempt and its outcome, with filters.
* ``/ui/settings/activity``: activity log on/off, how many weeks to keep, the weekly files.

Times are shown in this computer's local time zone (the app runs on the user's machine).
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.domain.send_safety import UNDO_CHOICES, SendSettings
from mailhub.services.send_safety import STATUSES, AuditFilters
from mailhub.web.pages.accounts import _form, _one
from mailhub.web.templating import render

router = APIRouter()

CHECKS = (
    ("check_external", "Recipients outside my organization (other domains than my accounts')"),
    ("check_many", "Many recipients"),
    ("check_attachment", "The text mentions an attachment but none is attached"),
    ("check_subject", "Empty subject"),
    ("check_account", "Answering from another account than the one the mail came to"),
)


def local_time(when: datetime | None) -> str:
    return when.astimezone().strftime("%Y-%m-%d %a %H:%M:%S") if when else ""


def local_iso(value: object) -> str:
    try:
        return local_time(datetime.fromisoformat(str(value)))
    except ValueError:
        return ""


def _accounts(request: Request) -> list[Any]:
    return [a for a in request.app.state.mh.accounts.overview() if not a.is_web]


def _sending_ctx(request: Request, **extra: object) -> dict[str, Any]:
    return {
        "s": request.app.state.mh.send_safety.settings(),
        "undo_choices": UNDO_CHOICES,
        "checks": CHECKS,
        "accounts": _accounts(request),
        "held": request.app.state.mh.send_safety.held(AccountScope.all()),
        "error": None,
        "saved": False,
        "nav": "sending",
        **extra,
    }


@router.get("/ui/settings/sending", response_class=HTMLResponse)
def sending_page(request: Request) -> HTMLResponse:
    return render(request, "settings/sending.html", _sending_ctx(request))


@router.post("/ui/settings/sending", response_class=HTMLResponse)
async def save_sending(request: Request) -> HTMLResponse:
    form = await _form(request)
    svc = request.app.state.mh.send_safety
    try:
        undo = int(_one(form, "undo_seconds", "10"))
        many = int(_one(form, "many_threshold", "10"))
        ids = frozenset(int(v) for v in form.get("disabled_account", []))
    except ValueError:
        return render(
            request, "settings/_sending_form.html", _sending_ctx(request, error="Invalid value.")
        )
    new = SendSettings(
        undo_seconds=undo,
        many_threshold=many,
        disabled=_one(form, "disabled") == "1",
        disabled_accounts=ids,
        **{key: _one(form, key) == "1" for key, _ in CHECKS},
    )
    try:
        svc.save(new)
    except ValidationError as exc:
        return render(request, "settings/_sending_form.html", _sending_ctx(request, error=str(exc)))
    return render(request, "settings/_sending_form.html", _sending_ctx(request, saved=True))


def _day(value: str | None, end: bool = False) -> datetime | None:
    """A local calendar day from a date input, as a UTC time (start, or end when ``end``)."""
    if not value:
        return None
    try:
        d = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValidationError("dates look like 2026-12-13") from exc
    if end:
        d += timedelta(days=1)
    return datetime.combine(d, time()).astimezone().astimezone(UTC)


@router.get("/ui/settings/sent-audit", response_class=HTMLResponse)
def audit_page(
    request: Request,
    account: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    since: Annotated[str | None, Query()] = None,
    until: Annotated[str | None, Query()] = None,
) -> HTMLResponse:
    error = None
    entries: list[Any] = []
    scope = AccountScope.all()
    try:
        if account:
            scope = AccountScope.of(int(account))
        filters = AuditFilters(
            status=status or None, text=q, since=_day(since), until=_day(until, end=True)
        )
        entries = request.app.state.mh.send_safety.audit(scope, filters)
    except (ValueError, ValidationError) as exc:
        error = str(exc) if isinstance(exc, ValidationError) else "Invalid filter."
    ctx = {
        "entries": entries,
        "accounts": _accounts(request),
        "statuses": STATUSES,
        "f": {
            "account": account or "",
            "status": status or "",
            "q": q or "",
            "since": since or "",
            "until": until or "",
        },
        "error": error,
        "local_time": local_time,
        "local_iso": local_iso,
        "nav": "audit",
    }
    return render(request, "settings/audit.html", ctx)


def _activity_ctx(request: Request, week: str | None, **extra: object) -> dict[str, Any]:
    log = request.app.state.mh.activity
    weeks = log.weeks()
    enabled, keep = log.settings()
    chosen = week or (weeks[0].name if weeks else None)
    text, error = "", None
    if chosen:
        try:
            text = log.read_week(chosen)
        except NotFound as exc:
            error = str(exc)
    return {
        "enabled": enabled,
        "keep_weeks": keep,
        "weeks": weeks,
        "chosen": chosen,
        "text": text,
        "folder": str(log.directory),
        "error": error,
        "saved": False,
        "nav": "activity",
        **extra,
    }


@router.get("/ui/settings/activity", response_class=HTMLResponse)
def activity_page(
    request: Request, week: Annotated[str | None, Query(max_length=10)] = None
) -> HTMLResponse:
    return render(request, "settings/activity.html", _activity_ctx(request, week))


@router.post("/ui/settings/activity", response_class=HTMLResponse)
async def save_activity(request: Request) -> HTMLResponse:
    form = await _form(request)
    log = request.app.state.mh.activity
    keep_raw = _one(form, "keep", "all")
    try:
        keep = None if keep_raw == "all" else int(_one(form, "keep_weeks", "0"))
        log.configure(_one(form, "enabled") == "1", keep)
    except (ValueError, ValidationError) as exc:
        msg = str(exc) if isinstance(exc, ValidationError) else "Enter a number of weeks."
        return render(
            request, "settings/_activity_form.html", _activity_ctx(request, None, form_error=msg)
        )
    return render(request, "settings/_activity_form.html", _activity_ctx(request, None, saved=True))
