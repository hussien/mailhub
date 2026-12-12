"""T-SEC-02: loopback binding and session token."""

from __future__ import annotations

import ast
import inspect

import pytest

from mailhub import __main__ as entry
from mailhub.config import Settings
from tests.conftest import TOKEN


def test_t_sec_02_settings_always_loopback() -> None:
    assert Settings().host == "127.0.0.1"
    with pytest.raises(TypeError):
        Settings(host="0.0.0.0")  # type: ignore[call-arg]  # noqa: S104


def test_t_sec_02_entrypoint_binds_settings_host() -> None:
    tree = ast.parse(inspect.getsource(entry))
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "run"
    ]
    host_kw = [k for c in calls for k in c.keywords if k.arg == "host"]
    assert host_kw and ast.unparse(host_kw[0].value) == "settings.host"


def test_t_sec_02_non_loopback_client_rejected(remote_client) -> None:  # type: ignore[no-untyped-def]
    r = remote_client.get("/api/v1/accounts", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 403
    assert remote_client.get("/healthz").status_code == 403


def test_t_sec_02_no_token_401(anon_client) -> None:  # type: ignore[no-untyped-def]
    assert anon_client.get("/api/v1/accounts").status_code == 401
    r = anon_client.get("/api/v1/accounts", headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    assert anon_client.get("/healthz").status_code == 200


def test_t_sec_02_bad_launch_token_sets_no_cookie(anon_client) -> None:  # type: ignore[no-untyped-def]
    r = anon_client.get("/auth/launch?token=nope", follow_redirects=False)
    assert "set-cookie" not in r.headers
    assert anon_client.get("/api/v1/accounts").status_code == 401


def test_t_sec_02_valid_token_and_cookie(anon_client, browser) -> None:  # type: ignore[no-untyped-def]
    ok = anon_client.get("/api/v1/accounts", headers={"Authorization": f"Bearer {TOKEN}"})
    assert ok.status_code == 200 and ok.json() == []
    assert browser.get("/api/v1/accounts").status_code == 200
    assert browser.cookies.get("mh_session") == TOKEN


def test_dns_rebinding_host_rejected(browser) -> None:  # type: ignore[no-untyped-def]
    r = browser.get("/api/v1/accounts", headers={"Host": "evil.example:8765"})
    assert r.status_code == 403


def test_security_headers(browser) -> None:  # type: ignore[no-untyped-def]
    r = browser.get("/")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
