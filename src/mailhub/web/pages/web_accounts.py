"""Web account pages: ``/ui/web/{id}`` (the slot the desktop window fills with Outlook on the
web) and the add form on the Accounts page.

In a normal browser the slot shows a card that explains the account opens in mailhub's desktop
window (Outlook does not allow being framed); in the desktop window, the window's own script
hides the card and lays the site's browser view over the slot.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from mailhub.domain.errors import MailhubError
from mailhub.domain.web_accounts import WEB_PRESETS
from mailhub.services.web_accounts import WebAccountService
from mailhub.web.pages.accounts import _form, _trigger
from mailhub.web.templating import render

router = APIRouter()


def _svc(request: Request) -> WebAccountService:
    service: WebAccountService = request.app.state.mh.web
    return service


@router.get("/ui/web/{account_id}", response_class=HTMLResponse)
def web_page(account_id: int, request: Request) -> HTMLResponse:
    w = _svc(request).get(account_id)
    return render(request, "web/page.html", {"w": w})


@router.post("/ui/web/{account_id}/seen")
def web_seen(account_id: int, request: Request) -> Response:
    """Opening the account clears its "new" badge."""
    _svc(request).seen(account_id)
    return Response(status_code=204)


def _add_context(request: Request, **extra: Any) -> dict[str, Any]:
    return {
        "web_presets": WEB_PRESETS,
        "web_form": {},
        "suggested_color": request.app.state.mh.accounts.suggested_color(),
        **extra,
    }


@router.post("/ui/accounts/web/add", response_class=HTMLResponse)
async def add_web_account(request: Request) -> Response:
    form = {k: v[0] for k, v in (await _form(request)).items() if v}
    try:
        added = _svc(request).add(
            name=form.get("web_name", ""),
            email=form.get("web_email", ""),
            preset=form.get("web_preset", "m365"),
            url=form.get("web_url", ""),
            color=form.get("web_color") or None,
        )
    except MailhubError as exc:
        ctx = _add_context(request, web_form=form, web_error=str(exc))
        return render(request, "accounts/web_form.html", ctx)
    w = _svc(request).get(added.id)
    ctx = _add_context(request, web_added=w, web_warning=added.warning)
    return _trigger(render(request, "accounts/web_form.html", ctx), "account-added")
