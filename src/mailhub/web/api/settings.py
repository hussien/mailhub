"""Settings JSON API under /api/v1: appearance (theme)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from mailhub.domain.theme import CHOICES, CUSTOMIZABLE, FONT_SIZES, PRESETS
from mailhub.services.appearance import AppearanceService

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
