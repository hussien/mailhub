"""Web accounts (Outlook on the web in the desktop window), server side, no Qt (T-WEB-*).

Covers adding (presets, https-only validation), the sidebar and Accounts page markup, the
``/ui/web/{id}`` slot page and its browser-mode card, staying out of sync, scopes, groups,
search, folders and compose (T-FLT-01), badges and notifications, and removal.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

import pytest
from starlette.testclient import TestClient

from mailhub.domain.errors import ValidationError
from mailhub.domain.web_accounts import (
    belongs_to_site,
    may_notify,
    notification_origins,
    title_unread,
    validate_web_url,
)
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind

pytestmark = pytest.mark.integration


def _mail_account(app: Any, name: str = "Gmail") -> int:
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        a = AccountFactory(display_name=name)
        inbox = FolderFactory(account=a)
        MessageFactory(folder=inbox, subject="pineapple report")
        return int(a.id)


def _add(browser: TestClient, **form: str) -> str:
    data = {"preset": "m365", "email": "me@concordia.ca", "display_name": "Concordia", **form}
    data = {f"web_{'name' if k == 'display_name' else k}": v for k, v in data.items()}
    r = browser.post("/ui/accounts/web/add", data=data)
    assert r.status_code == 200, r.text
    return r.text


def _web_id(app: Any, email: str = "me@concordia.ca") -> int:
    return next(w.id for w in app.state.mh.web.list() if w.email == email)


# -- adding and validation --


def test_t_web_01_add_with_presets(app: Any, browser: TestClient) -> None:
    html = _add(browser)
    assert "data-web-added" in html and "HX-Trigger" not in html
    _add(browser, preset="outlook_com", email="me@outlook.com", display_name="")
    _add(browser, preset="custom", url="https://outlook.office365.com/mail/", email="x@mcgill.ca")
    got = {w.email: w for w in app.state.mh.web.list()}
    assert got["me@concordia.ca"].url == "https://outlook.office.com/mail/"
    assert got["me@concordia.ca"].provider == "outlook"
    assert got["me@outlook.com"].url == "https://outlook.live.com/mail/"
    assert got["me@outlook.com"].name == "me@outlook.com"  # blank name: the address
    assert got["x@mcgill.ca"].url == "https://outlook.office365.com/mail/"
    # Colours come from the palette: all different.
    assert len({w.color for w in got.values()}) == 3
    # Nothing secret is stored.
    with app.state.mh.sessions() as s:
        from mailhub.storage.models import Account

        for a in s.query(Account).all():
            assert a.secret_ref == "" and a.kind.value == "web"


def test_t_web_02_custom_urls_https_only(app: Any, browser: TestClient) -> None:
    for bad, why in [
        ("http://outlook.office.com/mail/", "Only https"),
        ("javascript:alert(1)", "full https"),
        ("https://user:pw@outlook.office.com/", "user name or password"),
        ("file:///etc/passwd", "full https"),
        ("", "Enter the web address"),
        ("https://exa mple.com/", "spaces"),
        ("http://127.0.0.1:9/mail/", "Only https"),  # loopback http only with the test setting
    ]:
        html = _add(browser, preset="custom", url=bad, email="a@b.c")
        assert "data-web-error" in html and why in html, (bad, html)
    assert app.state.mh.web.list() == []
    # Another https site is accepted, with a note that it is not a known Outlook address.
    html = _add(browser, preset="custom", url="https://webmail.example.org/", email="a@b.c")
    assert "data-web-added" in html and "data-web-warning" in html
    # Duplicate address, bad email, unknown preset.
    assert "already added" in _add(browser, preset="custom", url="https://x.org/", email="a@b.c")
    assert "email address" in _add(browser, email="not-an-address")
    assert "Pick Microsoft 365" in _add(browser, preset="gopher")


def test_t_web_02_url_rules_unit() -> None:
    assert validate_web_url(" HTTPS://Outlook.Office.com ") == "https://outlook.office.com/"
    assert (
        validate_web_url("http://127.0.0.1:8123/mail/?a=1#x", allow_loopback_http=True)
        == "http://127.0.0.1:8123/mail/?a=1"
    )
    with pytest.raises(ValidationError):
        validate_web_url("http://example.org/", allow_loopback_http=True)
    with pytest.raises(ValidationError):
        validate_web_url("https://outlook.office.com:99999/")
    site = "https://outlook.office.com/mail/"
    assert belongs_to_site("https://login.microsoftonline.com/common/oauth2", site)
    assert belongs_to_site("https://outlook.office.com/mail/deeplink", site)
    assert belongs_to_site("https://concordiauniversity-my.sharepoint.com/x", site)
    assert not belongs_to_site("https://example.org/", site)
    assert not belongs_to_site("https://login.microsoftonline.com/", "https://mail.example.org/")
    assert not belongs_to_site("https://evil-microsoft.com/", site)
    assert may_notify("https://outlook.cloud.microsoft", site)
    assert may_notify("https://outlook.office.com", site)
    assert not may_notify("https://login.microsoftonline.com", site)
    assert not may_notify("https://evil.example", site)
    assert may_notify("https://mail.example.org", "https://mail.example.org/inbox")
    assert notification_origins("https://mail.example.org/x") == ["https://mail.example.org"]
    assert "https://outlook.cloud.microsoft" in notification_origins(site)
    assert title_unread("Inbox (3) - Outlook") == 3
    assert title_unread("Mail - Hussein - Outlook") is None


def test_t_web_02_api_add(app: Any, browser: TestClient) -> None:
    r = browser.post("/api/v1/web-accounts", json={"email": "me@concordia.ca", "name": "Concordia"})
    assert r.status_code == 201, r.text
    r = browser.post(
        "/api/v1/web-accounts",
        json={"email": "a@b.c", "preset": "custom", "url": "http://example.org/"},
    )
    assert r.status_code == 400
    listed = browser.get("/api/v1/web-accounts").json()
    assert [(w["name"], w["url"], w["unread"]) for w in listed] == [
        ("Concordia", "https://outlook.office.com/mail/", 0)
    ]


# -- sidebar, pages --


def test_t_web_03_sidebar_lists_web_accounts_with_links(app: Any, browser: TestClient) -> None:
    mail = _mail_account(app)
    _add(browser, display_name="<b>Concordia</b> & co", color="#123456")
    wid = _web_id(app)
    html = browser.get("/ui/accounts/picker").text
    assert f'data-web-account-id="{wid}"' in html
    assert f'href="/ui/web/{wid}"' in html
    assert "background: #123456" in html
    assert "&lt;b&gt;Concordia&lt;/b&gt; &amp; co" in html and "<b>Concordia" not in html
    assert re.search(r'class="web-marker"[^>]*>web<', html)
    # Outlook on the web: its mail is copied (read-only), so it can be selected too.
    assert re.findall(r'name="account_id" value="(\d+)"', html) == [str(mail), str(wid)]
    # The open account is marked when the picker is loaded for its page.
    html = browser.get(f"/ui/accounts/picker?web_open={wid}").text
    assert 'aria-current="page"' in html and f"web_open={wid}" in html


def test_t_web_03_only_web_accounts_still_show_the_picker(app: Any, browser: TestClient) -> None:
    # A web account that is not Outlook on the web: its mail is never collected, so no checkbox.
    _add(browser, preset="custom", url="https://webmail.example.org/", email="a@b.c")
    html = browser.get("/ui/accounts/picker").text
    assert "No accounts yet" not in html and "picker-web" in html
    assert 'name="account_id"' not in html


def test_t_web_04_web_page_slot_and_browser_card(app: Any, browser: TestClient) -> None:
    _add(browser, display_name="<script>x</script>")
    wid = _web_id(app)
    r = browser.get(f"/ui/web/{wid}")
    assert r.status_code == 200
    html = r.text
    assert re.search(
        rf'<section id="web-account" class="web-slot" data-web-account="{wid}"\s+'
        r'data-web-url="https://outlook.office.com/mail/"',
        html,
    )
    assert "uv run mailhub --window" in html
    link = re.search(r"<a [^>]*data-web-open[^>]*>", html)
    assert link is not None
    assert 'href="https://outlook.office.com/mail/"' in link.group(0)
    assert 'target="_blank"' in link.group(0) and 'rel="noopener noreferrer"' in link.group(0)
    assert "copies this account's inbox" in html and "read-only" in html
    assert "<script>x</script>" not in html and "&lt;script&gt;x&lt;/script&gt;" in html
    assert f'hx-post="/ui/web/{wid}/seen"' in html
    assert f"/ui/accounts/picker?web_open={wid}" in html
    # A mail account or unknown id is not a web page.
    assert browser.get(f"/ui/web/{_mail_account(app)}").status_code == 404
    assert browser.get("/ui/web/999").status_code == 404


def test_t_web_05_accounts_page_form_and_card(app: Any, browser: TestClient) -> None:
    html = browser.get("/ui/accounts").text
    assert "Add Outlook on the web account" in html
    assert 'hx-post="/ui/accounts/web/add"' in html
    for p in ("m365", "outlook_com", "custom"):
        assert f'value="{p}"' in html
    assert 'name="web_email"' in html
    _add(browser)
    wid = _web_id(app)
    card = browser.get("/ui/accounts/list").text
    assert "data-web-account" in card and "Pause sync" not in card.split("web-card")[1]
    assert "deletes its browser data" in card and "cookies" in card
    # Edit name, colour, notifications.
    r = browser.post(
        f"/ui/accounts/{wid}/settings", data={"display_name": "Concordia U", "color": "#00aa00"}
    )
    assert r.status_code == 200 and "Saved." in r.text
    w = app.state.mh.web.get(wid)
    assert (w.name, w.color, w.notifications) == ("Concordia U", "#00aa00", False)


# -- not synced, not a mail scope --


def test_t_web_06_never_synced(app: Any, browser: TestClient) -> None:
    _add(browser)
    wid = _web_id(app)
    sync = app.state.mh.sync
    sync.start(wid)
    sync.start_all()
    assert sync.tasks == {} and sync.workers == {}
    st = browser.get(f"/api/v1/accounts/{wid}/status")
    assert st.status_code == 200 and st.json()["pending_operations"] == 0
    assert browser.get(f"/ui/accounts/{wid}/status").status_code == 200
    for action in ("pause", "resume"):
        r = browser.post(f"/api/v1/accounts/{action}".replace("accounts/", f"accounts/{wid}/"))
        assert r.status_code == 400 and "web account" in r.json()["message"]
    r = browser.post(f"/api/v1/accounts/{wid}/reauth", json={"password": "x"})
    assert r.status_code == 400


def test_t_flt_01_web_accounts_are_not_a_mail_scope(app: Any, browser: TestClient) -> None:
    """A web account whose mail is not collected (not Outlook on the web) is never a scope."""
    mail = _mail_account(app)
    _add(browser, preset="custom", url="https://webmail.example.org/", email="me@concordia.ca")
    wid = _web_id(app)
    assert [a["id"] for a in browser.get("/api/v1/accounts").json()] == [mail]
    counts = browser.get("/api/v1/accounts/unread-counts").json()
    assert [c["account_id"] for c in counts] == [mail]
    r = browser.put("/api/v1/scope", json={"account_ids": [wid]})
    assert r.status_code == 400 and "unknown accounts" in r.json()["message"]
    r = browser.post("/api/v1/account-groups", json={"name": "W", "account_ids": [mail, wid]})
    assert r.status_code == 400
    # Selecting all mail accounts is "All"; the web account is ignored if posted.
    r = browser.post("/ui/accounts/scope", data={"account_id": [str(wid)]})
    assert r.status_code == 200
    assert browser.get("/api/v1/scope").json()["accounts"] == "all"
    folders = browser.get("/api/v1/folders").json()
    assert [f["account_id"] for f in folders["accounts"]] == [mail]
    assert "Concordia" not in browser.get("/ui/inbox/folders").text
    r = browser.get("/api/v1/search", params={"q": "pineapple", "accounts": "all"})
    assert r.status_code == 200 and wid not in {i["account_id"] for i in r.json()["items"]}
    r = browser.get("/api/v1/search", params={"q": "pineapple", "accounts": str(wid)})
    assert r.status_code == 200 and r.json()["items"] == []
    ui = browser.get("/ui/accounts/unread-counts").json()
    assert [a["id"] for a in ui["accounts"]] == [mail]
    assert ui["web"] == [{"id": wid, "unread": 0}]
    # Compose cannot send from it.
    r = browser.post("/api/v1/drafts", json={"account_id": wid})
    assert r.status_code == 404
    assert wid not in {c.id for c in app.state.mh.accounts.overview() if not c.is_web}


# -- badges and notifications --


def test_t_web_07_notifications_and_badges(app: Any, browser: TestClient) -> None:
    _add(browser)
    wid = _web_id(app)
    bus = app.state.mh.bus
    r = browser.post(
        f"/api/v1/web-accounts/{wid}/notification", json={"title": "New mail", "body": "Hi"}
    )
    assert r.json() == {"shown": True, "unread": 1}
    event = bus.history[-1]
    assert event.kind == "web.notification"
    assert event.data == {
        "account_id": wid,
        "name": "Concordia",
        "title": "New mail",
        "body": "Hi",
        "notify": True,
        "unread": 1,
    }
    assert re.search(
        rf'data-unread-for="{wid}"\s+aria-label="new">1<', browser.get("/ui/accounts/picker").text
    )
    # Notifications off: still counted, not shown.
    app.state.mh.accounts.update(wid, notifications=False)
    r = browser.post(f"/api/v1/web-accounts/{wid}/notification", json={"title": "x"})
    assert r.json() == {"shown": False, "unread": 2}
    # Opening the account clears the count.
    assert browser.post(f"/ui/web/{wid}/seen").status_code == 204
    assert app.state.mh.web.badge(wid) == 0
    assert bus.history[-1].kind == "web.unread" and bus.history[-1].data["unread"] == 0
    # A count in the site's title wins over the notification count.
    r = browser.put(f"/api/v1/web-accounts/{wid}/title-unread", json={"count": 5})
    assert r.status_code == 204
    browser.post(f"/api/v1/web-accounts/{wid}/notification", json={"title": "y"})
    assert app.state.mh.web.badge(wid) == 5
    browser.put(f"/api/v1/web-accounts/{wid}/title-unread", json={"count": None})
    assert app.state.mh.web.badge(wid) == 1
    assert (
        browser.put(f"/api/v1/web-accounts/{wid}/title-unread", json={"count": -1}).status_code
        == 422
    )
    # Mail accounts are not web accounts.
    mail = _mail_account(app)
    r = browser.post(f"/api/v1/web-accounts/{mail}/notification", json={"title": "x"})
    assert r.status_code == 404


def test_t_web_07_sse_forwards_web_events() -> None:
    from mailhub.web.pages.events import FORWARDED

    assert {"web.notification", "web.unread", "web.accounts"} <= FORWARDED


# -- removal --


def test_t_web_08_removal_deletes_profile_and_notices(app: Any, browser: TestClient) -> None:
    _add(browser)
    wid = _web_id(app)
    profile = app.state.mh.settings.web_profiles_dir / str(wid)
    (profile / "Cookies").parent.mkdir(parents=True)
    (profile / "Cookies").write_bytes(b"secret cookies")
    r = browser.delete(f"/ui/accounts/{wid}")
    assert r.status_code == 200
    assert not profile.exists()
    assert app.state.mh.web.list() == []
    assert app.state.mh.bus.history[-1].data == {"account_id": wid, "web": True}
    html = browser.get("/ui/accounts/picker").text
    assert "Outlook on the web) was removed" in html and "cookies" in html


def test_t_web_08_desktop_window_owns_the_profile(app: Any, browser: TestClient) -> None:
    """While the desktop window runs, it closes the profile and deletes it itself."""
    _add(browser)
    wid = _web_id(app)
    profile = app.state.mh.settings.web_profiles_dir / str(wid)
    profile.mkdir(parents=True)
    app.state.mh.accounts.desktop_attached = True
    assert browser.delete(f"/api/v1/accounts/{wid}").status_code == 204
    assert profile.exists()


def test_web_account_view_fields() -> None:
    from mailhub.services.web_accounts import WebAccount

    w = WebAccount(1, "n", "e@x", "#000000", "https://outlook.live.com/mail/", "outlook", True)
    assert w.is_outlook and not replace(w, url="https://example.org/").is_outlook
