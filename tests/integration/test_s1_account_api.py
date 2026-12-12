"""Account endpoints end to end over HTTP against GreenMail."""

from __future__ import annotations

import pytest

from tests.greenmail import GreenMail

pytestmark = pytest.mark.integration


def body(box, **kw):  # type: ignore[no-untyped-def]
    b = {
        "email": box.email,
        "username": box.login,
        "password": box.password,
        "imap_host": "127.0.0.1",
        "imap_port": 3143,
        "imap_security": "none",
        "smtp_host": "127.0.0.1",
        "smtp_port": 3025,
        "smtp_security": "none",
    }
    b.update(kw)
    return b


def test_account_lifecycle_over_api(browser, greenmail: GreenMail) -> None:  # type: ignore[no-untyped-def]
    box = greenmail.new_mailbox()
    r = browser.post("/api/v1/accounts/imap", json=body(box, password="nope"))
    assert r.status_code == 400 and "sign-in failed" in r.json()["message"]
    assert browser.get("/api/v1/accounts").json() == []

    with browser:  # run lifespan so background tasks have a loop
        r = browser.post("/api/v1/accounts/imap", json=body(box, display_name="Uni"))
        assert r.status_code == 201, r.text
        aid = r.json()["id"]
        assert browser.post(f"/api/v1/accounts/{aid}/pause").status_code == 204
        assert browser.get(f"/api/v1/accounts/{aid}/status").json()["state"] == "paused"
        r = browser.post("/api/v1/accounts/imap", json=body(box))
        assert r.status_code == 400 and "already added" in r.json()["message"]
        assert browser.delete(f"/api/v1/accounts/{aid}").status_code == 204
    assert browser.get("/api/v1/accounts").json() == []
    assert browser.get(f"/api/v1/accounts/{aid}/status").status_code == 404
