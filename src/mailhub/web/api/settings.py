"""Settings JSON API under /api/v1: appearance (theme), sending (undo delay, confirmation
checks, sending disabled), the Sent audit and the activity log."""

from __future__ import annotations

from dataclasses import replace
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from mailhub.domain.send_safety import UNDO_CHOICES, SendSettings
from mailhub.domain.theme import CHOICES, CUSTOMIZABLE, FONT_SIZES, PRESETS
from mailhub.services.activity import MAX_KEEP_WEEKS
from mailhub.services.appearance import AppearanceService
from mailhub.services.send_safety import AUDIT_LIMIT, AuditFilters
from mailhub.web.deps import Scope

router = APIRouter()


class ThemeIn(BaseModel):
    preset: str
    custom: dict[str, str] = Field(default_factory=dict)
    font_size: str = "medium"


def _svc(request: Request) -> AppearanceService:
    return AppearanceService(request.app.state.mh.sessions, request.app.state.mh.bus)


@router.get("/settings/theme")
def get_theme(request: Request) -> dict[str, Any]:
    return {
        **_svc(request).get().to_json(),
        "choices": list(CHOICES),
        "presets": {
            p.name: {"label": p.label, "scheme": p.scheme, "colors": p.colors}
            for p in PRESETS.values()
        },
        "customizable": list(CUSTOMIZABLE),
        "font_sizes": list(FONT_SIZES),
    }


@router.put("/settings/theme")
def put_theme(body: ThemeIn, request: Request) -> dict[str, Any]:
    return _svc(request).save(body.preset, body.custom, body.font_size).to_json()


# -- send safety ---------------------------------------------------------------------------


class SendingIn(BaseModel):
    undo_seconds: int | None = None
    check_external: bool | None = None
    check_many: bool | None = None
    many_threshold: int | None = None
    check_attachment: bool | None = None
    check_subject: bool | None = None
    check_account: bool | None = None
    disabled: bool | None = None
    disabled_accounts: list[int] | None = None


@router.get("/settings/sending")
def get_sending(request: Request) -> dict[str, Any]:
    out: dict[str, Any] = request.app.state.mh.send_safety.settings().to_json()
    out["undo_choices"] = list(UNDO_CHOICES)
    return out


@router.put("/settings/sending")
def put_sending(body: SendingIn, request: Request) -> dict[str, Any]:
    """Change some of the Sending settings (fields left out keep their value)."""
    svc = request.app.state.mh.send_safety
    changes = body.model_dump(exclude_none=True)
    if "disabled_accounts" in changes:
        changes["disabled_accounts"] = frozenset(changes["disabled_accounts"])
    saved: SendSettings = svc.save(replace(svc.settings(), **changes))
    return saved.to_json()


@router.get("/send-audit")
def send_audit(
    request: Request,
    scope: Scope,
    status: str | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=AUDIT_LIMIT)] = 100,
) -> list[dict[str, Any]]:
    filters = AuditFilters(status=status or None, text=q)
    return [e.to_json() for e in request.app.state.mh.send_safety.audit(scope, filters, limit)]


# -- activity log ----------------------------------------------------------------------------


class ActivityIn(BaseModel):
    enabled: bool
    keep_weeks: int | None = Field(default=None, ge=1, le=MAX_KEEP_WEEKS)


@router.get("/settings/activity")
def get_activity(request: Request) -> dict[str, Any]:
    log = request.app.state.mh.activity
    enabled, keep = log.settings()
    return {
        "enabled": enabled,
        "keep_weeks": keep,
        "folder": str(log.directory),
        "weeks": [{"name": w.name, "label": w.label, "size": w.size} for w in log.weeks()],
    }


@router.put("/settings/activity")
def put_activity(body: ActivityIn, request: Request) -> dict[str, Any]:
    request.app.state.mh.activity.configure(body.enabled, body.keep_weeks)
    return get_activity(request)


@router.get("/activity/{week}", response_class=PlainTextResponse)
def activity_week(week: str, request: Request) -> PlainTextResponse:
    """One week's log file as plain text (e.g. ``/api/v1/activity/2026-W50``)."""
    return PlainTextResponse(request.app.state.mh.activity.read_week(week))
