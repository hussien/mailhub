"""The Chats tab, server side (no Qt): built-in apps, adding your own, changing, ordering and
removing apps, the slot page, the sidebar, badges and notifications (T-CHAT-05..12)."""

from __future__ import annotations

import base64
from typing import Any

import pytest
from starlette.testclient import TestClient

from mailhub.domain.errors import NotFound, ValidationError
from mailhub.events import Event

pytestmark = pytest.mark.integration
PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20).decode()


def _names(app: Any) -> list[str]:
    return [a.name for a in app.state.mh.chat.list()]


def _events(app: Any) -> list[Event]:
    got: list[Event] = []
    app.state.mh.bus.subscribe(got.append)
    return got


def test_t_chat_05_built_in_apps_are_there_from_the_start(app: Any, browser: TestClient) -> None:
    assert _names(app) == ["Microsoft Teams", "Zoom", "Google Meet"]
    apps = browser.get("/api/v1/chat-apps").json()
    assert [a["preset"] for a in apps] == ["teams", "zoom", "meet"]
    assert apps[0]["url"] == "https://teams.microsoft.com/v2/"
    # The top bar has the Chats tab on every page.
    assert 'href="/ui/chat" data-chat-tab' in browser.get("/ui/tags").text


def test_t_chat_06_chats_tab_opens_the_app_used_last(app: Any, browser: TestClient) -> None:
    svc = app.state.mh.chat
    first, second = svc.list()[0].id, svc.list()[1].id
    r = browser.get("/ui/chat", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/ui/chat/{first}"
    assert browser.post(f"/ui/chat/{second}/opened").status_code == 204
    assert (
        browser.get("/ui/chat", follow_redirects=False).headers["location"] == f"/ui/chat/{second}"
    )
    # No apps at all: the manager.
    for a in svc.list():
        svc.remove(a.id)
    assert browser.get("/ui/chat", follow_redirects=False).headers["location"] == "/ui/chat/manage"
    assert "No apps" in browser.get("/ui/chat/manage").text


def test_t_chat_07_slot_page_and_sidebar(app: Any, browser: TestClient) -> None:
    teams = app.state.mh.chat.list()[0]
    html = browser.get(f"/ui/chat/{teams.id}").text
    assert f'id="chat-app" class="web-slot chat-slot" data-chat-app="{teams.id}"' in html
    assert f'hx-post="/ui/chat/{teams.id}/opened"' in html
    # In a browser: open it in its own tab.
    assert 'data-chat-open href="https://teams.microsoft.com/v2/" target="_blank"' in html
    # The left pane: every app with its icon, the current one marked.
    assert html.count("data-chat-link=") == 3
    assert (
        f'data-chat-link="{teams.id}" title="Microsoft Teams"\n         aria-current="page"' in html
    )
    assert "/static/img/chat/teams.svg" in html and "/static/img/chat/meet.svg" in html
    assert "+ Add or manage apps" in html
    assert browser.get("/static/img/chat/zoom.svg").status_code == 200
    assert browser.get("/ui/chat/999").status_code == 404


def test_t_chat_08_add_built_in_and_own_apps(app: Any, browser: TestClient) -> None:
    got = _events(app)
    html = browser.post(
        "/ui/chat/apps",
        data={
            "preset": "custom",
            "name": "Slack",
            "url": "https://app.slack.com/client",
            "color": "#4A154B",
            "icon": PNG,
        },
    )
    assert html.status_code == 200 and "Added Slack." in html.text
    assert html.headers["HX-Trigger"] == "chat-changed"
    slack = app.state.mh.chat.list()[-1]
    assert (slack.name, slack.url, slack.color, slack.icon) == (
        "Slack",
        "https://app.slack.com/client",
        "#4a154b",
        PNG,
    )
    assert any(e.kind == "chat.apps" and e.data["app_id"] == slack.id for e in got)
    side = browser.get("/ui/chat/sidebar").text
    assert f'src="{PNG}"' in side
    # A built-in app again (a second Teams, e.g. for another organization): the custom fields
    # left in the form do not change it.
    browser.post(
        "/ui/chat/apps",
        data={"preset": "teams", "name": "", "url": "", "color": "#6b7280", "icon": PNG},
    )
    teams2 = app.state.mh.chat.list()[-1]
    assert (teams2.name, teams2.color, teams2.icon, teams2.preset) == (
        "Microsoft Teams",
        "#5b5fc7",
        None,
        "teams",
    )
    # An app without a picture shows its initials on its colour.
    app.state.mh.chat.add(name="Element chat", url="https://app.element.io/")
    side = browser.get("/ui/chat/sidebar").text
    assert ">EC</span>" in side


@pytest.mark.parametrize(
    ("form", "message"),
    [
        ({"preset": "custom", "name": "X", "url": ""}, "Enter the app&#39;s web address"),
        ({"preset": "custom", "name": "X", "url": "http://chat.example.com/"}, "Only https://"),
        ({"preset": "custom", "name": "", "url": "https://chat.example.com/"}, "Enter a name"),
        (
            {
                "preset": "custom",
                "name": "X",
                "url": "https://c.example.com/",
                "icon": "data:image/svg+xml;base64,PHN2Zz4=",
            },
            "PNG, JPEG, GIF or WebP",
        ),
        ({"preset": "skype"}, "Pick Microsoft Teams"),
    ],
)
def test_t_chat_09_add_is_checked(
    app: Any, browser: TestClient, form: dict[str, str], message: str
) -> None:
    html = browser.post("/ui/chat/apps", data=form).text
    assert message in html and 'role="alert"' in html
    assert len(app.state.mh.chat.list()) == 3
    # What was typed stays in the form.
    if form.get("url"):
        assert form["url"] in html


def test_t_chat_10_change_order_and_remove(app: Any, browser: TestClient) -> None:
    svc = app.state.mh.chat
    teams, zoom, meet = svc.list()
    r = browser.post(
        f"/ui/chat/apps/{zoom.id}",
        data={
            "name": "Zoom (McGill)",
            "url": "https://mcgill.zoom.us/",
            "color": "#112233",
            "icon": PNG,
        },
    )
    assert "Saved Zoom (McGill)." in r.text
    z = svc.get(zoom.id)
    assert (z.name, z.url, z.color, z.icon, z.notifications) == (
        "Zoom (McGill)",
        "https://mcgill.zoom.us/",
        "#112233",
        PNG,
        False,
    )
    browser.post(
        f"/ui/chat/apps/{zoom.id}",
        data={
            "name": "Zoom",
            "url": z.url,
            "color": z.color,
            "clear_icon": "1",
            "notifications": "1",
        },
    )
    z = svc.get(zoom.id)
    assert z.icon is None and z.notifications and z.built_in_icon == "zoom"
    bad = browser.post(
        f"/ui/chat/apps/{zoom.id}", data={"name": "Zoom", "url": "ftp://x", "color": z.color}
    )
    assert "https://" in bad.text and "<details open>" in bad.text
    # Order.
    browser.post(f"/ui/chat/apps/{meet.id}/move", data={"step": "up"})
    assert _names(app) == ["Microsoft Teams", "Google Meet", "Zoom"]
    browser.post(f"/ui/chat/apps/{teams.id}/move", data={"step": "up"})  # already first
    assert _names(app) == ["Microsoft Teams", "Google Meet", "Zoom"]
    browser.post(f"/ui/chat/apps/{teams.id}/move", data={"step": "down"})
    assert _names(app) == ["Google Meet", "Microsoft Teams", "Zoom"]
    # Remove asks first, then removes; the window is told so it deletes the sign-in.
    ask = browser.get(f"/ui/chat/manage?confirm={teams.id}", headers={"HX-Request": "true"}).text
    assert "Its sign-in in MailHub" in ask and ask.lstrip().startswith("{#") is False
    browser.post(f"/ui/chat/{teams.id}/opened")
    got = _events(app)
    done = browser.post(f"/ui/chat/apps/{teams.id}/remove")
    assert "Removed Microsoft Teams and its sign-in." in done.text
    assert _names(app) == ["Google Meet", "Zoom"]
    assert any(e.kind == "chat.apps" and e.data.get("removed") for e in got)
    assert svc.last_opened() is None
    with pytest.raises(NotFound):
        svc.get(teams.id)


def test_t_chat_11_badges_and_notifications(app: Any, browser: TestClient) -> None:
    svc = app.state.mh.chat
    teams, zoom, _ = svc.list()
    got = _events(app)
    r = browser.post(
        f"/api/v1/chat-apps/{teams.id}/notification",
        json={"title": "Alice", "body": "Are you joining?"},
    )
    assert r.json() == {"shown": True, "unread": 1}
    note = next(e for e in got if e.kind == "chat.notification")
    assert note.data == {
        "app_id": teams.id,
        "name": "Microsoft Teams",
        "title": "Alice",
        "body": "Are you joining?",
        "notify": True,
        "unread": 1,
    }
    assert (
        f'data-chat-unread-for="{teams.id}" aria-label="new">1<'
        in browser.get("/ui/chat/sidebar").text
    )
    # The title count wins while the site shows one.
    browser.put(f"/api/v1/chat-apps/{teams.id}/title-unread", json={"count": 4})
    assert svc.badge(teams.id) == 4
    browser.put(f"/api/v1/chat-apps/{teams.id}/title-unread", json={"count": None})
    assert svc.badge(teams.id) == 1
    # Opening the app clears the "new" count.
    browser.post(f"/ui/chat/{teams.id}/opened")
    assert svc.badge(teams.id) == 0
    # Notifications off: counted, not shown.
    svc.update(zoom.id, notifications=False)
    r = browser.post(f"/api/v1/chat-apps/{zoom.id}/notification", json={"title": "x"})
    assert r.json() == {"shown": False, "unread": 1}
    assert browser.put("/api/v1/chat-apps/1/title-unread", json={"count": -1}).status_code == 422
    assert browser.post("/api/v1/chat-apps/999/notification", json={}).status_code == 404
    with pytest.raises(ValidationError):
        svc.set_title_unread(teams.id, 2_000_000)


def test_t_chat_12_api_needs_the_session(app: Any, anon_client: TestClient) -> None:
    assert anon_client.get("/api/v1/chat-apps").status_code == 401
    assert anon_client.post("/api/v1/chat-apps/1/notification", json={}).status_code == 401
    ok = anon_client.get(
        "/api/v1/chat-apps", headers={"Authorization": "Bearer " + app.state.mh.session_token}
    )
    assert ok.status_code == 200
    added = anon_client.post(
        "/api/v1/chat-apps",
        json={"preset": "custom", "name": "Chat", "url": "https://chat.example.com/"},
        headers={"Authorization": "Bearer " + app.state.mh.session_token},
    )
    assert added.status_code == 201
