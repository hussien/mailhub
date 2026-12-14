"""A small async JSON client for the REST providers (Gmail API, Google Calendar API, Microsoft
Graph), shared so every adapter maps HTTP failures to the same domain errors:

* 401: the access token is refreshed once (``force_refresh``) and the request is retried once;
  a second 401 means the sign-in is no longer valid (``AuthExpired``) (T-SYNC-04).
* 429, and 403 with a rate-limit reason: ``RateLimited`` with ``Retry-After`` in seconds.
* 404 and 410: ``NotFound`` (``Gone`` for 410, e.g. an expired Graph delta link).
* 400, 403 and other 4xx: ``Rejected``.
* 5xx, timeouts and network errors: ``ProviderUnavailable``.

Tokens are never logged. Tests pass an ``httpx.MockTransport`` (or any transport) to talk to
an in-process fake instead of the real service.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from mailhub.domain.errors import (
    AuthExpired,
    NotFound,
    ProviderUnavailable,
    RateLimited,
    Rejected,
)
from mailhub.domain.oauth import BearerTokens

log = logging.getLogger(__name__)
DEFAULT_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
_RATE_REASONS = frozenset(
    {"ratelimitexceeded", "userratelimitexceeded", "quotaexceeded", "toomanyrequests"}
)


class Gone(NotFound):
    """HTTP 410: the resource or sync token no longer exists (Graph delta, Calendar syncToken)."""


def retry_after_seconds(value: str | None) -> float | None:
    """``Retry-After`` as seconds: a number, or an HTTP date (relative to the response's Date
    header is not needed: providers send numbers in practice; a date counts as 60 s)."""
    if not value:
        return None
    v = value.strip()
    try:
        return max(0.0, float(v))
    except ValueError:
        pass
    try:
        parsedate_to_datetime(v)
    except (TypeError, ValueError):
        return None
    return 60.0


def _error_reason(resp: httpx.Response) -> tuple[str, str]:
    """(reason, message) from a Google or Graph error body, both lower-cased reason."""
    try:
        body = resp.json()
    except (ValueError, json.JSONDecodeError):
        return "", resp.text[:200]
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, str):  # OAuth token endpoint: {"error": "invalid_grant", ...}
        return err.lower(), str(body.get("error_description") or err)
    if not isinstance(err, dict):
        return "", ""
    reason = ""
    errors = err.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        reason = str(errors[0].get("reason") or "")
    reason = reason or str(err.get("status") or err.get("code") or "")
    return reason.lower(), str(err.get("message") or "")


def raise_for(resp: httpx.Response, what: str) -> None:
    """Map a failed response to a domain error. 401 is handled by the caller."""
    code = resp.status_code
    if code < 400:
        return
    reason, message = _error_reason(resp)
    detail = f"{what}: HTTP {code}" + (f" ({message})" if message else "")
    if code == 429 or (code == 403 and reason in _RATE_REASONS):
        raise RateLimited(detail, retry_after_seconds(resp.headers.get("Retry-After")))
    if code == 401:
        raise AuthExpired(f"{what}: the sign-in is no longer valid; sign in again")
    if code == 410:
        raise Gone(detail)
    if code == 404:
        raise NotFound(detail)
    if code >= 500:
        raise ProviderUnavailable(detail)
    raise Rejected(detail)


class ApiClient:
    """Authorized requests against one REST service (``base_url``)."""

    def __init__(
        self,
        base_url: str,
        tokens: BearerTokens,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        name: str = "server",
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._tokens = tokens
        self._name = name
        self._client = httpx.AsyncClient(
            base_url=self.base_url, transport=transport, timeout=timeout, follow_redirects=False
        )
        self.requests = 0  # counted for tests ("unchanged items are not refetched")
        self.refreshes = 0

    async def close(self) -> None:
        await self._client.aclose()

    async def _token(self, force: bool) -> str:
        return await asyncio.to_thread(lambda: self._tokens.access_token(force_refresh=force))

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        ok_statuses: tuple[int, ...] = (),
    ) -> httpx.Response:
        """Send one request (``url`` absolute or relative to ``base_url``). Retries once after
        a 401 with a refreshed token. Raises a domain error for any failure status not in
        ``ok_statuses``."""
        force = False
        for attempt in range(2):
            token = await self._token(force)
            hdrs = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            if headers:
                hdrs.update(headers)
            self.requests += 1
            try:
                resp = await self._client.request(
                    method, url, params=params, json=json_body, content=content, headers=hdrs
                )
            except httpx.TimeoutException as exc:
                raise ProviderUnavailable(f"{self._name}: timed out") from exc
            except httpx.HTTPError as exc:
                raise ProviderUnavailable(
                    f"cannot reach {self._name}: {type(exc).__name__}"
                ) from exc
            if resp.status_code == 401 and attempt == 0:
                log.info("%s: access token refused, refreshing once", self._name)
                self.refreshes += 1
                force = True
                continue
            if resp.status_code not in ok_statuses:
                raise_for(resp, self._name)
            return resp
        raise AuthExpired(f"{self._name}: the sign-in is no longer valid; sign in again")

    async def get_json(self, url: str, params: Mapping[str, Any] | None = None) -> Any:
        resp = await self.request("GET", url, params=params)
        return resp.json() if resp.content else {}

    async def post_json(
        self, url: str, body: Any = None, params: Mapping[str, Any] | None = None
    ) -> Any:
        resp = await self.request("POST", url, json_body=body, params=params)
        return resp.json() if resp.content else {}

    async def patch_json(self, url: str, body: Any) -> Any:
        resp = await self.request("PATCH", url, json_body=body)
        return resp.json() if resp.content else {}

    async def delete(self, url: str) -> None:
        await self.request("DELETE", url)

    async def get_bytes(self, url: str, params: Mapping[str, Any] | None = None) -> bytes:
        resp = await self.request("GET", url, params=params, headers={"Accept": "*/*"})
        return resp.content
