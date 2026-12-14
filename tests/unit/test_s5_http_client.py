"""Sprint 5 base: the shared REST client maps HTTP failures to domain errors and refreshes an
expired access token once (T-SYNC-04, client part)."""

from __future__ import annotations

import httpx
import pytest

from mailhub.domain.errors import (
    AuthExpired,
    NotFound,
    ProviderUnavailable,
    RateLimited,
    Rejected,
)
from mailhub.providers.http import ApiClient, Gone, retry_after_seconds


class Tokens:
    def __init__(self) -> None:
        self.n = 0
        self.forced = 0

    def access_token(self, *, force_refresh: bool = False) -> str:
        if force_refresh:
            self.forced += 1
            self.n += 1
        return f"tok{self.n}"


def client(handler: httpx.MockTransport, tokens: Tokens | None = None) -> ApiClient:
    return ApiClient("https://api.test/v1", tokens or Tokens(), transport=handler, name="Test")


async def test_t_sync_04_refreshes_once_after_401_and_retries() -> None:
    seen: list[str] = []

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers["Authorization"])
        if req.headers["Authorization"] == "Bearer tok0":
            return httpx.Response(401, json={"error": {"code": 401, "message": "expired"}})
        return httpx.Response(200, json={"ok": True})

    tokens = Tokens()
    c = client(httpx.MockTransport(handle), tokens)
    assert await c.get_json("things") == {"ok": True}
    assert seen == ["Bearer tok0", "Bearer tok1"]
    assert tokens.forced == 1 and c.refreshes == 1
    await c.close()


async def test_second_401_means_sign_in_again() -> None:
    c = client(httpx.MockTransport(lambda r: httpx.Response(401)))
    with pytest.raises(AuthExpired):
        await c.get_json("things")
    await c.close()


@pytest.mark.parametrize(
    ("status", "body", "headers", "error"),
    [
        (429, {}, {"Retry-After": "7"}, RateLimited),
        (403, {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}, {}, RateLimited),
        (403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}}, {}, Rejected),
        (404, {}, {}, NotFound),
        (410, {"error": {"code": "SyncStateNotFound"}}, {}, Gone),
        (400, {"error": "invalid_grant"}, {}, Rejected),
        (503, {}, {}, ProviderUnavailable),
    ],
)
async def test_status_maps_to_domain_error(
    status: int, body: dict[str, object], headers: dict[str, str], error: type[Exception]
) -> None:
    c = client(httpx.MockTransport(lambda r: httpx.Response(status, json=body, headers=headers)))
    with pytest.raises(error) as info:
        await c.get_json("x")
    if isinstance(info.value, RateLimited) and status == 429:
        assert info.value.retry_after == 7.0
    await c.close()


async def test_network_error_is_provider_unavailable() -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    c = client(httpx.MockTransport(boom))
    with pytest.raises(ProviderUnavailable, match="cannot reach Test"):
        await c.get_bytes("raw")
    await c.close()


def test_retry_after_parsing() -> None:
    assert retry_after_seconds("12") == 12.0
    assert retry_after_seconds("Wed, 21 Oct 2026 07:28:00 GMT") == 60.0
    assert retry_after_seconds("soon") is None
    assert retry_after_seconds(None) is None
