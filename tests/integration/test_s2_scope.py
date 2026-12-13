"""Sprint 2, agent C: account scope, saved groups, account removal, settings and unread counts.

T-FLT-01 (scope filters every account-data endpoint), T-FLT-04 (removing an account that is in
the scope and in groups), plus the groups API, the picker's UI routes and the signature
sanitizer (T-ACC-03 server side).
"""

from __future__ import annotations

import json
import re

import pytest
from sqlalchemy import func, select

from mailhub.services.accounts import sanitize_signature
from mailhub.storage.models import Account, Message
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind
from tests.greenmail import GreenMail

pytestmark = pytest.mark.integration


def _seed(app, n: int = 3, unread: tuple[int, ...] = (2, 3, 4)) -> list[int]:  # type: ignore[no-untyped-def]
    """``n`` accounts, each with an inbox holding ``unread[i]`` unread and one read message."""
    ids = []
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        for i in range(n):
            a = AccountFactory(display_name=f"Acct {'ABCDEFG'[i]}", color=f"#00000{i}")
            inbox = FolderFactory(account=a)
            archive = FolderFactory(account=a, remote_id="Archive", name="Archive", role=None)
            for _ in range(unread[i]):
                MessageFactory(folder=inbox)
            MessageFactory(folder=inbox, is_read=True)
            MessageFactory(folder=archive)  # unread but not in the inbox: not counted
            ids.append(a.id)
    return ids


def _route_exists(app, path: str) -> bool:  # type: ignore[no-untyped-def]
    return any(getattr(r, "path", None) == path for r in app.routes)


def _picker_checked(html: str) -> set[int]:
    return {int(m) for m in re.findall(r'value="(\d+)"\s+checked', html)}


def _picker_unchecked(html: str) -> set[int]:
    all_ids = {int(m) for m in re.findall(r'name="account_id" value="(\d+)"', html)}
    return all_ids - _picker_checked(html)


def _messages(app, account_id: int) -> int:  # type: ignore[no-untyped-def]
    with app.state.mh.sessions() as s:
        return int(
            s.scalar(select(func.count(Message.id)).where(Message.account_id == account_id)) or 0
        )


# -- T-FLT-01 --


def test_t_flt_01_scope_returns_only_selected_accounts(app, browser) -> None:  # type: ignore[no-untyped-def]
    a, b, c = _seed(app)
    r = browser.put("/api/v1/scope", json={"account_ids": [a, b]})
    assert r.status_code == 200, r.text
    param = browser.get("/api/v1/scope").json()["accounts"]
    assert param == f"{a},{b}"

    accounts = browser.get(f"/api/v1/accounts?accounts={param}").json()
    assert [x["id"] for x in accounts] == [a, b]

    counts = browser.get(f"/api/v1/accounts/unread-counts?accounts={param}").json()
    assert counts == [{"account_id": a, "unread": 2}, {"account_id": b, "unread": 3}]
    everything = browser.get("/api/v1/accounts/unread-counts").json()
    assert {x["account_id"] for x in everything} == {a, b, c}

    # The picker reads the saved scope server-side: A and B checked, C offered but unchecked.
    html = browser.get("/ui/accounts/picker").text
    assert _picker_checked(html) == {a, b}
    assert _picker_unchecked(html) == {c}
    assert f'data-unread-for="{c}"' in html  # badges for every account, scope or not

    if _route_exists(app, "/api/v1/folders"):
        folders = browser.get(f"/api/v1/folders?accounts={param}").json()
        items = folders if isinstance(folders, list) else folders.get("items", [])
        assert items, folders
        assert {f["account_id"] for f in items} <= {a, b}
    if _route_exists(app, "/api/v1/messages"):
        msgs = browser.get(f"/api/v1/messages?accounts={param}").json()
        items = msgs if isinstance(msgs, list) else msgs.get("items", msgs.get("messages", []))
        assert items, msgs
        assert {m["account_id"] for m in items} == {a, b}


def test_t_flt_01_folders_and_messages_routes_after_merge(app, browser) -> None:  # type: ignore[no-untyped-def]
    """Documents what still needs checking once agent A's list API is merged."""
    missing = [p for p in ("/api/v1/messages", "/api/v1/folders") if not _route_exists(app, p)]
    if missing:
        pytest.skip(f"not in this branch (agent A's feature group): {', '.join(missing)}")


# -- T-FLT-04 --


def test_t_flt_04_removed_account_leaves_scope_and_groups(app, browser) -> None:  # type: ignore[no-untyped-def]
    a, b, c = _seed(app)
    browser.put("/api/v1/scope", json={"account_ids": [a, b]})
    work = browser.post("/api/v1/account-groups", json={"name": "Work", "account_ids": [a, b]})
    solo = browser.post("/api/v1/account-groups", json={"name": "Only B", "account_ids": [b]})
    other = browser.post("/api/v1/account-groups", json={"name": "Other", "account_ids": [a, c]})
    assert work.status_code == solo.status_code == other.status_code == 201
    assert _messages(app, b) > 0

    r = browser.delete(f"/api/v1/accounts/{b}")
    assert r.status_code == 204, r.text

    assert browser.get("/api/v1/scope").json() == {"accounts": str(a), "narrowed": False}
    groups = {g["name"]: g["account_ids"] for g in browser.get("/api/v1/account-groups").json()}
    assert groups == {"Work": [a], "Other": [a, c]}  # "Only B" was left empty: deleted
    assert _messages(app, b) == 0
    assert [x["id"] for x in browser.get("/api/v1/accounts").json()] == [a, c]
    assert b not in {x["account_id"] for x in browser.get("/api/v1/accounts/unread-counts").json()}
    assert browser.get(f"/api/v1/accounts/unread-counts?accounts={b}").json() == []

    # Every page still renders, and the picker explains what happened.
    for path in ("/ui/accounts", "/ui/accounts/list", "/", f"/ui/accounts/{b}/status"):
        assert browser.get(path).status_code == 200, path
    html = browser.get("/ui/accounts/picker").text
    assert "Acct B was removed" in html
    assert "dropped from your account selection" in html
    assert "Work" in html and "Only B" in html  # named in the notice
    assert _picker_checked(html) == {a}
    notice_id = int(re.search(r'data-notice-id="(\d+)"', html).group(1))  # type: ignore[union-attr]
    r = browser.post(f"/ui/accounts/notices/{notice_id}/dismiss")
    assert r.status_code == 200 and "was removed" not in r.text
    assert "was removed" not in browser.get("/ui/accounts/picker").text
    assert app.state.mh.bus.kinds()[-1] == "account.removed"


def test_t_flt_04_removing_the_only_selected_account_falls_back_to_all(app, browser) -> None:  # type: ignore[no-untyped-def]
    a, b, c = _seed(app)
    browser.put("/api/v1/scope", json={"account_ids": [b]})
    r = browser.delete(f"/ui/accounts/{b}")  # the settings page's remove button
    assert r.status_code == 200
    assert json.loads(r.headers["HX-Trigger"]) == {"accounts-changed": True}
    assert browser.get("/api/v1/scope").json()["accounts"] == "all"
    html = browser.get("/ui/accounts/picker").text
    assert _picker_checked(html) == {a, c}
    assert "dropped from your account selection" in html


def test_t_flt_04_account_deleted_behind_our_back_narrows_once_with_notice(app, browser) -> None:  # type: ignore[no-untyped-def]
    a, b, _c = _seed(app)
    browser.put("/api/v1/scope", json={"account_ids": [a, b]})
    with app.state.mh.sessions() as s, s.begin():
        s.delete(s.get(Account, b))
    html = browser.get("/ui/accounts/picker").text
    assert "no longer exists" in html
    assert _picker_checked(html) == {a}
    assert "no longer exists" not in browser.get("/ui/accounts/picker").text
    assert browser.get("/api/v1/scope").json() == {"accounts": str(a), "narrowed": False}


def test_remove_unknown_account_is_404_not_500(app, browser) -> None:  # type: ignore[no-untyped-def]
    _seed(app, 1, (1,))
    r = browser.delete("/api/v1/accounts/999")
    assert r.status_code == 404 and r.json()["code"] == "not_found"


# -- groups API --


def test_groups_api_rename_change_members_delete(app, browser) -> None:  # type: ignore[no-untyped-def]
    a, b, c = _seed(app)
    g = browser.post("/api/v1/account-groups", json={"name": " Work ", "account_ids": [b, a, a]})
    assert g.status_code == 201
    gid = g.json()["id"]
    assert g.json() == {"id": gid, "name": "Work", "account_ids": [a, b]}
    browser.post("/api/v1/account-groups", json={"name": "Home", "account_ids": [c]})

    r = browser.patch(f"/api/v1/account-groups/{gid}", json={"name": "Office"})
    assert r.json() == {"id": gid, "name": "Office", "account_ids": [a, b]}
    r = browser.patch(f"/api/v1/account-groups/{gid}", json={"account_ids": [c, a]})
    assert r.json()["account_ids"] == [a, c]
    r = browser.patch(f"/api/v1/account-groups/{gid}", json={"name": "Office"})  # same name ok
    assert r.status_code == 200

    bad = [
        ({"name": "Home"}, 400),  # clash
        ({"name": "   "}, 400),
        ({"account_ids": []}, 400),  # an empty group is never stored
        ({"account_ids": [999]}, 400),
    ]
    for body, code in bad:
        r = browser.patch(f"/api/v1/account-groups/{gid}", json=body)
        assert r.status_code == code, (body, r.text)
    assert browser.patch("/api/v1/account-groups/999", json={"name": "x"}).status_code == 404

    assert browser.delete(f"/api/v1/account-groups/{gid}").status_code == 204
    assert browser.delete(f"/api/v1/account-groups/{gid}").status_code == 404
    assert [g["name"] for g in browser.get("/api/v1/account-groups").json()] == ["Home"]


# -- picker UI routes --


def test_t_flt_02_picker_never_saves_an_empty_scope(app, browser) -> None:  # type: ignore[no-untyped-def]
    a, b, c = _seed(app)
    r = browser.post("/ui/accounts/scope", content=f"account_id={a}&account_id={c}")
    assert r.status_code == 200
    assert json.loads(r.headers["HX-Trigger"]) == {"scope-changed": True}
    assert browser.get("/api/v1/scope").json()["accounts"] == f"{a},{c}"
    assert _picker_checked(r.text) == {a, c}

    r = browser.post("/ui/accounts/scope", content="")  # every box unticked
    assert r.status_code == 200
    assert "At least one account must be selected" in r.text
    assert browser.get("/api/v1/scope").json()["accounts"] == "all"
    assert _picker_checked(r.text) == {a, b, c}

    r = browser.post("/ui/accounts/scope", content="account_id=999")  # unknown only
    assert browser.get("/api/v1/scope").json()["accounts"] == "all"
    assert "At least one account" in r.text

    browser.post("/ui/accounts/scope", content=f"account_id={a}")
    r = browser.post("/ui/accounts/scope", content=f"account_id={a}&account_id={b}&account_id={c}")
    assert browser.get("/api/v1/scope").json()["accounts"] == "all"  # every account = All

    browser.post("/ui/accounts/scope", content=f"account_id={b}")
    r = browser.post("/ui/accounts/scope", content=f"account_id={b}&all=1")
    assert browser.get("/api/v1/scope").json()["accounts"] == "all"

    r = browser.post("/ui/accounts/scope", content="account_id=x")
    assert r.status_code == 400 and r.json()["code"] == "validation"


def test_picker_groups_save_apply_rename_delete(app, browser) -> None:  # type: ignore[no-untyped-def]
    a, _b, c = _seed(app)
    browser.post("/ui/accounts/scope", content=f"account_id={a}&account_id={c}")
    r = browser.post("/ui/accounts/groups", content="name=Work")
    assert r.status_code == 200 and 'data-group="Work"' in r.text
    gid = browser.get("/api/v1/account-groups").json()[0]["id"]
    assert browser.get("/api/v1/account-groups").json()[0]["account_ids"] == [a, c]
    assert re.search(r'class="group-chip active" data-group="Work"', r.text)

    browser.post("/ui/accounts/scope", content="all=1")
    r = browser.post(f"/ui/accounts/groups/{gid}/apply")
    assert json.loads(r.headers["HX-Trigger"]) == {"scope-changed": True}
    assert browser.get("/api/v1/scope").json()["accounts"] == f"{a},{c}"
    assert _picker_checked(r.text) == {a, c}

    r = browser.post("/ui/accounts/groups", content="name=Work")  # duplicate
    assert r.status_code == 400 and "already exists" in r.json()["message"]

    r = browser.patch(f"/ui/accounts/groups/{gid}", content="name=Day+job")
    assert r.status_code == 200 and 'data-group="Day job"' in r.text
    r = browser.delete(f"/ui/accounts/groups/{gid}")
    assert r.status_code == 200 and "group-chip" not in r.text
    assert browser.get("/api/v1/account-groups").json() == []


def test_picker_with_no_accounts(app, browser) -> None:  # type: ignore[no-untyped-def]
    r = browser.get("/ui/accounts/picker")
    assert r.status_code == 200 and "No accounts yet" in r.text
    r = browser.post("/ui/accounts/groups", content="name=Work")
    assert r.status_code == 400
    r = browser.post("/ui/accounts/scope", content="")
    assert r.status_code == 200 and "At least one" not in r.text


def test_picker_reload_after_account_change_fires_scope_changed(app, browser) -> None:  # type: ignore[no-untyped-def]
    _seed(app, 1, (1,))
    assert "HX-Trigger" not in browser.get("/ui/accounts/picker").headers
    r = browser.get("/ui/accounts/picker?changed=1")
    assert json.loads(r.headers["HX-Trigger"]) == {"scope-changed": True}


def test_picker_escapes_account_names(app, browser) -> None:  # type: ignore[no-untyped-def]
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        AccountFactory(display_name="<img src=x onerror=alert(1)>")
    html = browser.get("/ui/accounts/picker").text
    assert "<img src=x" not in html and "&lt;img src=x onerror=alert(1)&gt;" in html


# -- unread counts used by notifications (MAIL-6) --


def test_t_mail_09_unread_counts_json(app, browser) -> None:  # type: ignore[no-untyped-def]
    a, b = _seed(app, 2, (2, 0))
    browser.patch(f"/api/v1/accounts/{b}", json={"notifications": False})
    r = browser.get("/ui/accounts/unread-counts")
    assert r.headers["cache-control"] == "no-store"
    got = {x["id"]: x for x in r.json()["accounts"]}
    assert got[a]["unread"] == 2 and got[a]["notifications"] is True
    assert got[b]["unread"] == 0 and got[b]["notifications"] is False
    assert got[a]["newest_id"] > 0 and got[a]["newest_subject"].startswith("Subject")
    assert got[a]["name"] == "Acct A"


# -- settings: name, color, signature (T-ACC-03 server side) --


def test_t_acc_03_signature_sanitizer() -> None:
    dirty = (
        "Best,\n<b>Ana</b> 🌻<script>alert(1)</script>"
        '<img src=x onerror="alert(2)"><a href="javascript:alert(3)" onclick="x()">bad</a>'
        '<a href="https://ex.org/a?b=1&c=2">site</a><style>p{}</style>'
        '<p style="color:red" onmouseover="y()">para<i>open'
        "<iframe src=//evil></iframe><svg><g onload=alert(4)></g></svg>"
        "<a href=' jav&#x09;ascript:alert(5)'>x</a><a href=mailto:a@b.c>m</a>"
    )
    clean = sanitize_signature(dirty)
    for bad in ("script", "onerror", "onclick", "onmouseover", "javascript", "<img", "style",
                "iframe", "<svg", "onload", "alert"):  # fmt: skip
        assert bad not in clean.lower(), (bad, clean)
    assert clean.startswith("Best,\n<b>Ana</b> 🌻")
    assert "<a>bad</a>" in clean  # unsafe link: text kept, href dropped
    assert '<a href="https://ex.org/a?b=1&amp;c=2" rel="noopener">site</a>' in clean
    assert "<p>para<i>open<a>x</a>" in clean and clean.endswith("</i></p>")  # balanced
    assert '<a href="mailto:a@b.c" rel="noopener">m</a>' in clean
    assert sanitize_signature("1 < 2 & 3 > 2") == "1 &lt; 2 &amp; 3 &gt; 2"
    assert sanitize_signature("a<br/>b<br>c</b>") == "a<br>b<br>c"
    assert sanitize_signature("<b><i>x</b>y") == "<b><i>x</i></b>y"


def test_t_acc_03_settings_saved_and_validated(app, browser) -> None:  # type: ignore[no-untyped-def]
    (a,) = _seed(app, 1, (0,))
    sig = "Ana 🚀 " + ("x" * 10_240) + "<script>bad()</script><img src=x onerror=alert(1)>"
    from urllib.parse import urlencode

    body = urlencode(
        {"display_name": "Work 🚀", "color": "#FF8800", "signature": sig, "notifications": "1"}
    )
    r = browser.post(f"/ui/accounts/{a}/settings", content=body)
    assert r.status_code == 200 and "Saved." in r.text
    assert json.loads(r.headers["HX-Trigger"]) == {"accounts-changed": True}
    acct = app.state.mh.accounts.overview()[0]
    assert acct.display_name == "Work 🚀" and acct.color == "#ff8800" and acct.notifications
    assert acct.signature_html == "Ana 🚀 " + "x" * 10_240
    picker = browser.get("/ui/accounts/picker").text
    assert "Work 🚀" in picker and "background: #ff8800" in picker

    r = browser.post(f"/ui/accounts/{a}/settings", content="display_name=&color=red")
    assert "the color must look like" in r.text
    assert app.state.mh.accounts.overview()[0].color == "#ff8800"
    r = browser.post(f"/ui/accounts/{a}/settings", content="display_name=&color=%23000000")
    acct = app.state.mh.accounts.overview()[0]
    assert acct.display_name == acct.email  # blank name falls back to the address
    assert acct.notifications is False and acct.signature_html == ""

    r = browser.patch(f"/api/v1/accounts/{a}", json={"signature_html": "<b onclick=x>Hi</b>"})
    assert r.status_code == 204
    assert app.state.mh.accounts.overview()[0].signature_html == "<b>Hi</b>"
    r = browser.patch(f"/api/v1/accounts/{a}", json={"color": "blue"})
    assert r.status_code == 422
    assert browser.patch("/api/v1/accounts/999", json={"color": "#000000"}).status_code == 404


# -- accounts page and add form --


def test_t_acc_08_accounts_page_shows_state_error_and_pending(app, browser, clock) -> None:  # type: ignore[no-untyped-def]
    from mailhub.storage.models import AccountState

    a, b = _seed(app, 2, (0, 0))
    with app.state.mh.sessions() as s, s.begin():
        x, y = s.get(Account, a), s.get(Account, b)
        x.state, x.last_error, x.last_error_at = AccountState.ERROR, "rate limited", clock.now()
        y.state, y.last_sync_at = AccountState.IDLE, clock.now()
    html = browser.get("/ui/accounts").text
    assert "Error" in html and "rate limited" in html and "2026-03-02 09:00:00 UTC" in html
    assert 'class="state-badge state-idle">Idle' in html
    assert "0 pending in outbox" in html
    status = browser.get(f"/ui/accounts/{a}/status").text
    assert 'data-state="error"' in status and "rate limited" in status
    assert f"account_id == {a}" in status  # live updates only for this account's events


def test_t_acc_02_add_form_shows_validation_errors(app, browser) -> None:  # type: ignore[no-untyped-def]
    from urllib.parse import urlencode

    base = {
        "preset": "custom",
        "email": "me@example.org",
        "password": "pw",
        "imap_host": "imap.example.org",
        "imap_port": "993",
        "imap_security": "ssl",
        "smtp_host": "smtp.example.org",
        "smtp_port": "465",
        "smtp_security": "ssl",
    }
    cases = [
        ({"email": "nope"}, "valid email"),
        ({"imap_port": "abc"}, "Ports must be numbers"),
        ({"smtp_port": "70000"}, "between 1 and 65535"),
        ({"imap_security": "tls9"}, "Unknown connection security"),
        ({"password": ""}, "Enter the password"),
        ({"smtp_host": ""}, "server names"),
    ]
    for override, text in cases:
        r = browser.post("/ui/accounts/add", content=urlencode({**base, **override}))
        assert r.status_code == 200 and text in r.text, (override, r.text[:300])
        assert 'value="imap.example.org"' in r.text or override.get("imap_host") == ""
    assert browser.get("/api/v1/accounts").json() == []
    page = browser.get("/ui/accounts").text
    assert "imap.gmail.com" in page and "outlook.office365.com" in page  # presets offered


def test_t_acc_02_add_form_connection_test_error_then_success(
    app, browser, greenmail: GreenMail
) -> None:  # type: ignore[no-untyped-def]
    from urllib.parse import urlencode

    box = greenmail.new_mailbox()
    form = {
        "email": box.email,
        "username": box.login,
        "password": "wrong",
        "imap_host": "127.0.0.1",
        "imap_port": "3143",
        "imap_security": "none",
        "smtp_host": "127.0.0.1",
        "smtp_port": "3025",
        "smtp_security": "none",
        "display_name": "Uni",
    }
    r = browser.post("/ui/accounts/add", content=urlencode(form))
    assert "IMAP sign-in failed" in r.text and 'role="alert"' in r.text
    assert "HX-Trigger" not in r.headers
    assert browser.get("/api/v1/accounts").json() == []
    with browser:  # lifespan running, so the first sync can start
        r = browser.post("/ui/accounts/add", content=urlencode({**form, "password": box.password}))
        assert f"Added {box.email}" in r.text
        assert json.loads(r.headers["HX-Trigger"]) == {"account-added": True}
        got = browser.get("/api/v1/accounts").json()
        assert [(x["email"], x["display_name"]) for x in got] == [(box.email, "Uni")]
        aid = got[0]["id"]
        r = browser.post(f"/ui/accounts/{aid}/pause")
        assert 'data-state="paused"' in r.text and "Resume sync" in r.text
        r = browser.post(f"/ui/accounts/{aid}/reauth", content="password=wrong")
        assert "sign-in failed" in r.text
        r = browser.post(f"/ui/accounts/{aid}/reauth", content="password=")
        assert "Enter the password" in r.text
        r = browser.post(f"/ui/accounts/{aid}/resume")
        assert "Pause sync" in r.text
        r = browser.post(
            f"/ui/accounts/{aid}/reauth", content=urlencode({"password": box.password})
        )
        assert "Signed in again." in r.text
        assert browser.delete(f"/ui/accounts/{aid}").status_code == 200
    assert browser.get("/api/v1/accounts").json() == []
