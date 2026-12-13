"""Settings pages: appearance (theme picker) and the generated theme stylesheet."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from mailhub.domain.errors import ValidationError
from mailhub.domain.theme import (
    CUSTOMIZABLE,
    FONT_SIZES,
    PRESETS,
    SYSTEM,
    ThemeSettings,
    resolved,
    stylesheet,
)
from mailhub.services.appearance import AppearanceService
from mailhub.web.pages.accounts import _form
from mailhub.web.templating import render

router = APIRouter()

LABELS = {
    "accent": "Accent (buttons, links)",
    "bg": "Background",
    "surface": "Sidebar",
    "fg": "Text",
    "topbar_bg": "Top bar",
}


def _svc(request: Request) -> AppearanceService:
    return AppearanceService(request.app.state.mh.sessions, request.app.state.mh.bus)


@router.get("/ui/theme.css")
def theme_css() -> Response:
    return Response(stylesheet(), media_type="text/css", headers={"Cache-Control": "no-cache"})


def _context(current: ThemeSettings, **extra: object) -> dict[str, object]:
    base = current.preset if current.preset in PRESETS else "light"
    colors = resolved(ThemeSettings(base, current.custom if current.preset in PRESETS else {}))
    return {
        "current": current,
        "presets": list(PRESETS.values()),
        "system": SYSTEM,
        "custom_fields": [(k, LABELS[k], colors[k], k in current.custom) for k in CUSTOMIZABLE],
        "font_sizes": list(FONT_SIZES),
        "error": None,
        "saved": False,
        **extra,
    }


@router.get("/ui/settings/appearance", response_class=HTMLResponse)
def appearance_page(request: Request) -> HTMLResponse:
    return render(request, "settings/appearance.html", _context(_svc(request).get()))


@router.post("/ui/settings/appearance", response_class=HTMLResponse)
async def save_appearance(request: Request) -> Response:
    form = {k: v[0] for k, v in (await _form(request)).items()}
    custom = (
        {k: form.get(f"custom_{k}", "") for k in CUSTOMIZABLE}
        if form.get("use_custom") == "1"
        else {}
    )
    svc = _svc(request)
    try:
        svc.save(form.get("preset", "light"), custom, form.get("font_size", "medium"))
    except ValidationError as exc:
        # 200, not 422: htmx does not swap error responses, and the form must show why.
        return render(
            request, "settings/_appearance_form.html", _context(svc.get(), error=str(exc))
        )
    # The theme sits on <html>, so the whole page reloads to apply it everywhere.
    return Response(status_code=204, headers={"HX-Refresh": "true"})


@router.post("/ui/settings/appearance/reset", response_class=HTMLResponse)
def reset_appearance(request: Request) -> Response:
    _svc(request).reset()
    return Response(status_code=204, headers={"HX-Refresh": "true"})
