"""Sprint 2, agent C, browser journeys: account picker and saved groups (T-FLT-03), account
settings (T-ACC-03), per-account sync status (T-ACC-08) and per-account notifications
(T-MAIL-09). The apps run with real sync workers against GreenMail.

These tests drive the picker on the accounts page (``/ui/accounts``), which embeds the same
``/ui/accounts/picker`` partial the inbox page loads into ``#account-picker``.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from mailhub.config import Settings
from mailhub.domain.errors import RateLimited
from mailhub.providers.imap_smtp.adapter import ImapSmtpProvider
from mailhub.security.secrets import EncryptedFileSecretStore
from mailhub.storage.models import Account
from mailhub.sync.backoff import CircuitBreaker
from mailhub.web.app import create_app
from tests.e2e.conftest import TOKEN, LiveApp, _free_port
from tests.greenmail import GreenMail, Mailbox

pytestmark = pytest.mark.e2e


# -- harness: apps that can be restarted on the same data directory ----------------------


class Apps:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.running: list[tuple[LiveApp, uvicorn.Server, threading.Thread]] = []

    def start(self) -> LiveApp:
        port = _free_port()
        settings = Settings(data_dir=self.tmp_path / "data", port=port)
        app = create_app(
            settings,
            secret_store=EncryptedFileSecretStore(self.tmp_path / "secrets"),
            session_token=TOKEN,
        )
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("app server did not start")
            time.sleep(0.05)
        live = LiveApp(app, f"http://127.0.0.1:{port}", settings)
        self.running.append((live, server, thread))
        return live

    def stop(self, live: LiveApp) -> None:
        for i, (app, server, thread) in enumerate(self.running):
            if app is live:
                server.should_exit = True
                thread.join(15)
                app.app.state.mh.engine.dispose()
                del self.running[i]
                return

    def stop_all(self) -> None:
        for live, *_ in list(self.running):
            self.stop(live)


@pytest.fixture
def apps(tmp_path: Path) -> Iterator[Apps]:
    a = Apps(tmp_path)
    yield a
    a.stop_all()


@pytest.fixture
def open_page(browser) -> Iterator[Callable[..., Any]]:  # type: ignore[no-untyped-def]
    contexts = []

    def _open(live: LiveApp, path: str = "/ui/accounts", init_script: str | None = None) -> Any:
        context = browser.new_context()
        contexts.append(context)
        if init_script:
            context.add_init_script(init_script)
        p = context.new_page()
        p.set_default_timeout(15_000)
        p.goto(live.launch_url)
        p.goto(live.base_url + path)
        p.wait_for_function("() => window.htmx !== undefined && window.Alpine !== undefined")
        return p

    yield _open
    for c in contexts:
        c.close()


def _csrf(page: Any) -> str:
    return next(c["value"] for c in page.context.cookies() if c["name"] == "mh_csrf")


def _api(page: Any, live: LiveApp, method: str, path: str, body: object = None) -> Any:
    r = page.request.fetch(
        live.base_url + path,
        method=method,
        headers={"X-CSRF-Token": _csrf(page), "Content-Type": "application/json"},
        data=None if body is None else json.dumps(body),
    )
    assert r.ok, (r.status, r.text())
    return r.json() if r.status != 204 else None


def _account_body(box: Mailbox, **kw: object) -> dict[str, object]:
    b: dict[str, object] = {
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


def _add(page: Any, live: LiveApp, box: Mailbox, **kw: object) -> int:
    return int(_api(page, live, "POST", "/api/v1/accounts/imap", _account_body(box, **kw))["id"])


def _wait_for(cond: Callable[[], bool], timeout: float = 20.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


def _status(page: Any, live: LiveApp, aid: int) -> dict[str, Any]:
    return dict(_api(page, live, "GET", f"/api/v1/accounts/{aid}/status"))


def _checked(page: Any) -> set[int]:
    page.wait_for_selector(".picker input[name=account_id]")
    return set(
        page.eval_on_selector_all(
            ".picker input[name=account_id]:checked", "els => els.map(e => Number(e.value))"
        )
    )


def _swapping(page: Any, action: Callable[[], None]) -> None:
    """Run ``action`` and wait until the picker it causes to re-render has been swapped in."""
    page.evaluate("document.querySelector('.picker').dataset.stale = '1'")
    action()
    page.wait_for_selector(".picker:not([data-stale])")


def _raw_mail(to: str, subject: str) -> bytes:
    return (
        f"From: Sender <sender@remote.test>\r\nTo: {to}\r\nSubject: {subject}\r\n"
        f"Message-ID: <{uuid.uuid4().hex}@remote.test>\r\n"
        "Date: Mon, 2 Mar 2026 09:00:00 +0000\r\n\r\nHello\r\n"
    ).encode()


# -- T-FLT-03 ----------------------------------------------------------------------------


def test_t_flt_03_selection_and_group_survive_reload_and_restart(  # type: ignore[no-untyped-def]
    apps: Apps, open_page, greenmail: GreenMail
) -> None:
    live = apps.start()
    page = open_page(live)
    a, b, c = (
        _add(page, live, greenmail.new_mailbox(), display_name=name) for name in ("A", "B", "C")
    )
    page.reload()
    assert _checked(page) == {a, b, c}

    _swapping(page, lambda: page.locator(f".picker input[value='{b}']").uncheck())
    assert _api(page, live, "GET", "/api/v1/scope")["accounts"] == f"{a},{c}"
    assert _checked(page) == {a, c}

    # Unticking the last box is blocked in the UI (T-FLT-02): one always stays selected.
    _swapping(page, lambda: page.locator(f".picker input[value='{a}']").uncheck())
    assert _api(page, live, "GET", "/api/v1/scope")["accounts"] == str(c)
    page.locator(f".picker input[value='{c}']").click()
    page.locator(".picker-hint").wait_for(state="visible")
    assert page.locator(f".picker input[value='{c}']").is_checked()
    assert _api(page, live, "GET", "/api/v1/scope")["accounts"] == str(c)
    _swapping(page, lambda: page.locator(f".picker input[value='{a}']").check())
    assert _api(page, live, "GET", "/api/v1/scope")["accounts"] == f"{a},{c}"

    page.fill(".group-save input[name=name]", "Work")
    _swapping(page, lambda: page.click(".group-save button[type=submit]"))
    page.locator(".group-chip[data-group='Work']").wait_for()
    assert page.locator(".group-chip[data-group='Work']").get_attribute("aria-pressed") == "true"

    page.reload()
    assert _checked(page) == {a, c}
    assert page.locator(".group-chip[data-group='Work']").is_visible()

    page.context.close()  # an open event stream would hold up the server's shutdown
    apps.stop(live)
    live2 = apps.start()
    page2 = open_page(live2)
    assert _checked(page2) == {a, c}
    assert page2.locator(".group-chip[data-group='Work']").is_visible()

    _swapping(page2, lambda: page2.click(".picker-all"))
    assert page2.locator(".picker-all.active").count() == 1
    assert _checked(page2) == {a, b, c}
    assert _api(page2, live2, "GET", "/api/v1/scope")["accounts"] == "all"

    _swapping(page2, lambda: page2.click(".group-chip[data-group='Work']"))
    assert page2.locator(".group-chip.active[data-group='Work']").count() == 1
    assert _checked(page2) == {a, c}
    assert _api(page2, live2, "GET", "/api/v1/scope")["accounts"] == f"{a},{c}"


# -- T-ACC-03 ----------------------------------------------------------------------------

EVIL = "<script>alert('x')</script><img src=x onerror=\"alert('y')\"><b>Bold</b>"


def test_t_acc_03_name_color_signature_persist_and_are_sanitized(  # type: ignore[no-untyped-def]
    apps: Apps, open_page, greenmail: GreenMail
) -> None:
    live = apps.start()
    page = open_page(live)
    dialogs: list[str] = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    box = greenmail.new_mailbox()

    # Add through the form: the connection test error is shown clearly first.
    form = page.locator("#add-account form")
    page.select_option("#add-account select[name=preset]", "gmail")
    assert form.locator("input[name=imap_host]").input_value() == "imap.gmail.com"
    assert form.locator("input[name=smtp_port]").input_value() == "465"
    page.select_option("#add-account select[name=preset]", "custom")
    for name, value in {
        "email": box.email,
        "username": box.login,
        "password": "wrong-password",
        "imap_host": "127.0.0.1",
        "imap_port": "3143",
        "smtp_host": "127.0.0.1",
        "smtp_port": "3025",
        "display_name": "Plain",
    }.items():
        page.fill(f"#add-account input[name={name}]", value)
    page.select_option("#add-account select[name=imap_security]", "none")
    page.select_option("#add-account select[name=smtp_security]", "none")
    page.click("#add-account button[type=submit]")
    err = page.locator(".add-error")
    err.wait_for()
    assert "IMAP sign-in failed" in err.inner_text()
    # Fields are kept (except the password) so the user can fix and retry.
    assert page.locator("#add-account input[name=imap_host]").input_value() == "127.0.0.1"
    page.fill("#add-account input[name=password]", box.password)
    page.click("#add-account button[type=submit]")
    page.get_by_text(f"Added {box.email}").wait_for()
    card = page.locator(".account-card").first
    card.wait_for()

    signature = "Ana 🌻\n" + ("Lorem ipsum dolor sit amet. " * 366)[:10_240] + EVIL
    assert len(signature.encode()) > 10_000
    card.locator("input[name=display_name]").fill("Work 🚀")
    card.locator("input[name=color]").fill("#ff8800")
    card.locator("textarea[name=signature]").fill(signature)
    card.locator("button[type=submit].primary").click()
    page.get_by_text("Saved.").wait_for()

    def check(p: Any) -> None:
        c = p.locator(".account-card").first
        assert c.locator("input[name=display_name]").input_value() == "Work 🚀"
        assert c.locator("input[name=color]").input_value() == "#ff8800"
        sig = c.locator("textarea[name=signature]").input_value()
        assert sig.startswith("Ana 🌻\nLorem ipsum") and "<b>Bold</b>" in sig
        assert len(sig) > 10_000
        for bad in ("<script", "onerror", "alert", "<img"):
            assert bad not in sig
        p.locator(".picker .picker-name", has_text="Work 🚀").wait_for()
        dot = p.locator(".picker li .account-dot").first
        assert dot.evaluate("e => getComputedStyle(e).backgroundColor") == "rgb(255, 136, 0)"

    check(page)
    page.reload()
    check(page)
    page.context.close()  # an open event stream would hold up the server's shutdown
    apps.stop(live)
    live2 = apps.start()
    page2 = open_page(live2)
    check(page2)
    assert dialogs == []  # nothing in the signature ever ran


# -- T-ACC-08 ----------------------------------------------------------------------------


def test_t_acc_08_each_account_shows_its_own_error_until_next_good_sync(  # type: ignore[no-untyped-def]
    apps: Apps, open_page, greenmail: GreenMail, monkeypatch
) -> None:
    limited: set[str] = set()

    class Flaky:
        """The real provider, except that listing folders is rate limited while switched on."""

        def __init__(self, config, password: str) -> None:  # type: ignore[no-untyped-def]
            self._p = ImapSmtpProvider(config, password)
            self._email = config.email

        def __getattr__(self, name: str) -> Any:
            return getattr(self._p, name)

        async def list_folders(self):  # type: ignore[no-untyped-def]
            if self._email in limited:
                raise RateLimited("server asked to slow down (429)", retry_after=0.5)
            return await self._p.list_folders()

    monkeypatch.setattr("mailhub.web.app.ImapSmtpProvider", Flaky)
    monkeypatch.setattr("mailhub.sync.worker.ERROR_RETRY", 0.5)
    monkeypatch.setattr(
        "mailhub.sync.worker.CircuitBreaker", lambda clock: CircuitBreaker(clock, threshold=1000)
    )
    live = apps.start()
    page = open_page(live)
    box_a, box_b = greenmail.new_mailbox(), greenmail.new_mailbox()
    limited.add(box_a.email)
    a = _add(page, live, box_a, display_name="Limited")

    # B points at a port where nothing listens. Skip the connection test the way a server
    # that went away after the account was added would look to the worker.
    async def no_test(_config, _password) -> None:  # type: ignore[no-untyped-def]
        return None

    svc = live.app.state.mh.accounts
    real_test, svc._test = svc._test, no_test
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
    b = _add(page, live, box_b, display_name="Offline", imap_port=dead_port)
    svc._test = real_test

    page.reload()
    card_a = page.locator(f".account-card[data-account-id='{a}']")
    card_b = page.locator(f".account-card[data-account-id='{b}']")
    card_a.locator(".account-status[data-state='error'] .last-error time").wait_for()
    card_b.locator(".account-status[data-state='error'] .last-error time").wait_for()
    err_a = card_a.locator(".error-text").inner_text()
    err_b = card_b.locator(".error-text").inner_text()
    assert "slow down" in err_a and "refused" not in err_a.lower()
    assert "ConnectionRefused" in err_b or "refused" in err_b.lower(), err_b
    assert "slow down" not in err_b
    for card in (card_a, card_b):
        assert card.locator(".state-badge").inner_text() == "Error"
        assert card.locator(".last-error time").get_attribute("datetime")
        assert "pending in outbox" in card.locator(".pending").inner_text()

    # Fix both: the next sync of each succeeds and the page updates live (no reload).
    limited.clear()
    with live.app.state.mh.sessions() as s, s.begin():
        acct = s.get(Account, b)
        acct.config = {**acct.config, "imap_port": 3143}
    card_a.locator(".account-status[data-state='idle']").wait_for(timeout=20_000)
    card_b.locator(".account-status[data-state='idle']").wait_for(timeout=20_000)
    for card in (card_a, card_b):
        assert card.locator(".last-error").count() == 0
        assert card.locator(".state-badge").inner_text() == "Idle"
        assert card.locator(".last-sync time").count() == 1
    for aid in (a, b):
        st = _status(page, live, aid)
        assert st["state"] == "idle" and st["last_error"] is None


# -- T-MAIL-09 ---------------------------------------------------------------------------

NOTIFICATION_STUB = """
window.__notes = []; window.__permissionRequests = 0;
class FakeNotification {
  constructor(title, opts) {
    const o = opts || {};
    window.__notes.push({ title, body: o.body, tag: o.tag });
  }
  static requestPermission() {
    window.__permissionRequests += 1;
    FakeNotification.permission = "granted";
    return Promise.resolve("granted");
  }
}
FakeNotification.permission = "%s";
window.Notification = FakeNotification;
"""


def test_t_mail_09_notifications_only_for_accounts_that_want_them(  # type: ignore[no-untyped-def]
    apps: Apps, open_page, greenmail: GreenMail
) -> None:
    live = apps.start()
    setup = open_page(live)
    box_a, box_b = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = _add(setup, live, box_a, display_name="Alpha")
    b = _add(setup, live, box_b, display_name="Beta")
    _wait_for(
        lambda: all(_status(setup, live, i)["state"] == "idle" for i in (a, b)),
        what="first sync",
    )

    # Permission is asked from the button only, never on page load.
    asking = open_page(live, init_script=NOTIFICATION_STUB % "default")
    button = asking.locator("[data-notify-permission]")
    button.wait_for(state="visible")
    assert asking.evaluate("window.__permissionRequests") == 0
    button.click()
    asking.wait_for_function("() => window.__permissionRequests === 1")
    button.wait_for(state="hidden")

    page = open_page(live, init_script=NOTIFICATION_STUB % "granted")
    assert page.locator("[data-notify-permission]").is_hidden()
    # Turn notifications off for Beta through its settings card.
    card_b = page.locator(f".account-card[data-account-id='{b}']")
    card_b.locator("input[name=notifications]").uncheck()
    card_b.locator("button[type=submit].primary").click()
    card_b.get_by_text("Saved.").wait_for()
    page.wait_for_function("() => document.body.dataset.unreadReady === '1'")
    page.wait_for_function(f"() => document.querySelector('[data-unread-for=\"{b}\"]') !== null")
    time.sleep(1.0)  # let both workers enter IDLE on their inbox

    greenmail.deliver(box_a.email, _raw_mail(box_a.email, "For Alpha"))
    greenmail.deliver(box_b.email, _raw_mail(box_b.email, "For Beta"))

    page.wait_for_function(
        f"() => document.querySelector('[data-unread-for=\"{a}\"]').textContent === '1'"
        f" && document.querySelector('[data-unread-for=\"{b}\"]').textContent === '1'",
        timeout=30_000,
    )
    page.wait_for_function("() => window.__notes.length >= 1")
    time.sleep(1.0)  # any late notification for Beta would show up here
    notes = page.evaluate("window.__notes")
    assert len(notes) == 1, notes
    assert notes[0]["title"] == "New mail in Alpha"
    assert "For Alpha" in notes[0]["body"]
    assert notes[0]["tag"] == f"mailhub-{a}"
