"""Smoke test of the E2E harness: the shell loads with its scripts and the CSRF header."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.e2e


def test_shell_loads(page, live_app) -> None:  # type: ignore[no-untyped-def]
    assert page.title() == "MailHub"
    page.wait_for_function("() => window.htmx !== undefined && window.Alpine !== undefined")
    hx = page.get_attribute("body", "hx-headers") or ""
    csrf = next(c["value"] for c in page.context.cookies() if c["name"] == "mh_csrf")
    assert f'"X-CSRF-Token": "{csrf}"' in hx
    assert page.locator("#message-list").is_visible()
