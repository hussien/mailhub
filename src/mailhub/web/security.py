"""Local-server protection: loopback only, Host check, session token, CSRF (T-SEC-02, T-SEC-03).

Browsers get the session token once through ``/auth/launch?token=...`` (the URL the launcher
opens), which sets an HttpOnly, SameSite=Strict cookie plus a CSRF cookie. Every unsafe request
from a browser must echo the CSRF cookie in the ``X-CSRF-Token`` header and, when it sends an
Origin, come from the app's own origin. Non-browser clients send ``Authorization: Bearer``.
"""

from __future__ import annotations

import hmac
import ipaddress
from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

SESSION_COOKIE = "mh_session"
CSRF_COOKIE = "mh_csrf"
CSRF_HEADER = "x-csrf-token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Microsoft sends the browser back to http://localhost:{port}/auth/microsoft/callback (the
# loopback redirect URI registered in Entra). The session cookie belongs to 127.0.0.1, so it is
# not sent there: the route is public and accepts only a known, unexpired, single-use state.
OAUTH_CALLBACK_PATH = "/auth/microsoft/callback"
# Google sends the browser back to http://127.0.0.1:{port}/auth/google/callback: a cross-site
# navigation, so the SameSite=Strict session cookie is not sent. Public like the Microsoft one,
# GET only, and it acts only on a known, unexpired, single-use state.
GOOGLE_CALLBACK_PATH = "/auth/google/callback"
PUBLIC_PATHS = frozenset({"/healthz", "/auth/launch", OAUTH_CALLBACK_PATH, GOOGLE_CALLBACK_PATH})

# Content-Security-Policy for app pages. Trade-off: the vendored Alpine.js standard build
# evaluates x-data/x-on expressions with ``new Function`` and HTMX ``hx-on`` does the same, so
# script-src needs 'unsafe-eval'. Scripts still load only from our own origin: no inline
# <script> blocks and no inline on* handlers (keep templates free of them). The CSP-safe
# Alpine build would remove 'unsafe-eval' but restricts expressions; revisit when it is vendored.
# style-src allows inline styles for account colours and HTMX's indicator styles.
APP_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' 'unsafe-eval'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        # PDF.js (attachment viewer) renders in a module Worker loaded from our own origin.
        "worker-src 'self'",
        "frame-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)


def reader_frame_csp(*, allow_remote: bool) -> str:
    """CSP of the sandboxed mail-body document (``/ui/reader/{id}/frame``): nothing may load
    or run except inline styles and inline (``data:``) images; remote images only after the
    user allowed them for this message. ``sandbox`` repeats the iframe's own sandbox, so the
    document stays script-less even when opened directly. ``allow-same-origin`` (never with
    ``allow-scripts``) only lets the parent page measure the body to size the frame: without
    script permission nothing in the document can use that origin."""
    img = "img-src data:" + (" http: https:" if allow_remote else "")
    return "; ".join(
        [
            "default-src 'none'",
            img,
            "style-src 'unsafe-inline'",
            "font-src data:",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'self'",
            "sandbox allow-same-origin allow-popups allow-popups-to-escape-sandbox",
        ]
    )


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _eq(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(str(a), str(b))


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message}, status_code=status)


class SecurityGuard:
    def __init__(self, session_token: str, port: int) -> None:
        self.session_token = session_token
        self.allowed_hosts = frozenset({f"127.0.0.1:{port}", f"[::1]:{port}", "127.0.0.1"})
        # localhost only for the OAuth callback (its registered redirect URI uses localhost).
        self.callback_hosts = self.allowed_hosts | {f"localhost:{port}"}
        self.allowed_origins = frozenset({f"http://127.0.0.1:{port}", f"http://[::1]:{port}"})

    async def __call__(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        return add_security_headers(await self._guard(request, call_next))

    async def _guard(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        client = request.client.host if request.client else None
        if not is_loopback(client):
            return _error(403, "forbidden", "mailhub only accepts local connections")
        # DNS-rebinding defence: a page on another site resolving to 127.0.0.1 sends its own Host.
        path = request.url.path
        hosts = self.callback_hosts if path == OAUTH_CALLBACK_PATH else self.allowed_hosts
        if request.headers.get("host", "") not in hosts:
            return _error(403, "forbidden", "unexpected Host header")
        if path in (OAUTH_CALLBACK_PATH, GOOGLE_CALLBACK_PATH) and request.method not in (
            "GET",
            "HEAD",
        ):
            return _error(405, "method_not_allowed", "the sign-in callback accepts only GET")

        if path in PUBLIC_PATHS:
            return await call_next(request)

        bearer = request.headers.get("authorization", "")
        via_bearer = bearer.lower().startswith("bearer ") and _eq(
            bearer[7:].strip(), self.session_token
        )
        via_cookie = _eq(request.cookies.get(SESSION_COOKIE), self.session_token)
        if not (via_bearer or via_cookie):
            return _error(401, "unauthorized", "missing or invalid session token")

        if request.method not in SAFE_METHODS and not via_bearer:
            origin = request.headers.get("origin")
            if origin is not None and origin not in self.allowed_origins:
                return _error(403, "csrf", "cross-origin request rejected")
            if not _eq(request.headers.get(CSRF_HEADER), request.cookies.get(CSRF_COOKIE)):
                return _error(403, "csrf", "missing or invalid CSRF token")

        return await call_next(request)


def add_security_headers(response: Response) -> Response:
    """App-wide headers. A route that needs other values (the reader frame) sets its own."""
    response.headers.setdefault("Content-Security-Policy", APP_CSP)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    return response
