"""The only place a ``SendIntent`` is made: from the HTTP request of the user's Send action.

Two handlers call ``user_send_intent``: the compose form's Send (``POST /ui/compose/{id}/send``)
and the API (``POST /api/v1/drafts/{id}/send``). A test (``test_send_intent_sources``) keeps it
that way. The security middleware already checked the session and CSRF token; they are checked
again here so an intent can never come from a request that is not an authenticated user POST.
"""

from __future__ import annotations

import secrets

from fastapi import Request

from mailhub.domain.send_safety import SendIntent, SendNotAuthorized
from mailhub.web.security import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE, _eq


def user_send_intent(request: Request, origin: str, confirm: str | None = None) -> SendIntent:
    if request.method != "POST":
        raise SendNotAuthorized("sending needs the user's Send action")
    token = request.app.state.mh.session_token
    bearer = request.headers.get("authorization", "")
    via_bearer = bearer.lower().startswith("bearer ") and _eq(bearer[7:].strip(), token)
    via_browser = _eq(request.cookies.get(SESSION_COOKIE), token) and _eq(
        request.headers.get(CSRF_HEADER), request.cookies.get(CSRF_COOKIE)
    )
    if not (via_bearer or via_browser):
        raise SendNotAuthorized("sending needs the user's Send action")
    return SendIntent(
        token=secrets.token_urlsafe(24),
        origin=origin,
        issued_at=request.app.state.mh.clock.now(),
        confirm=(confirm or None),
    )
