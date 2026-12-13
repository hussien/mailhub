"""Search API and pages: T-FLT-01 (search respects the scope), T-SRCH-05 (UI: local results at
once, server-unavailable banner), API parameters, paging and escaping."""

from __future__ import annotations

import asyncio
import re
import time
from datetime import timedelta
from typing import Any

import pytest
from starlette.testclient import TestClient

from mailhub.domain.search_query import ServerQuery
from mailhub.storage.models import Folder, MessageTag, Tag
from mailhub.web.api import search as search_api
from tests.fixtures.factories import AccountFactory, FolderFactory, bind
from tests.integration.test_s3_search_service import T0, add_message

pytestmark = pytest.mark.integration


def seed(app: Any, n: int = 3, per: int = 2, word: str = "pineapple") -> list[int]:
    ids = []
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        for i in range(n):
            a = AccountFactory(email=f"acct{i}@example.org", color=f"#00000{i}")
            folder = FolderFactory(account=a)
            for j in range(per):
                add_message(
                    s,
                    folder,
                    subject=f"{word} {i}-{j}",
                    date=T0 - timedelta(hours=i * per + j),
                    atts=[],
                    body=f"some {word} text",
                )
            ids.append(a.id)
    return ids


class SlowWorker:
    def __init__(self, delay: float = 30.0, hits: list[int] | None = None) -> None:
        self.delay = delay
        self.hits = hits or []
        self.queries: list[ServerQuery] = []

    async def server_search(self, query: ServerQuery, folders: Any) -> list[int]:
        self.queries.append(query)
        await asyncio.sleep(self.delay)
        return self.hits

    async def close(self) -> None:
        pass


def test_t_flt_01_search_respects_scope(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    a, b, c = seed(app)
    assert browser.put("/api/v1/scope", json={"account_ids": [a, b]}).status_code == 200
    # No accounts=: the saved scope.
    items = browser.get("/api/v1/search", params={"q": "pineapple"}).json()["items"]
    assert {i["account_id"] for i in items} == {a, b}
    assert len(items) == 4
    # Explicit accounts= wins.
    items = browser.get("/api/v1/search", params={"q": "pineapple", "accounts": str(c)}).json()
    assert {i["account_id"] for i in items["items"]} == {c}
    everything = browser.get("/api/v1/search", params={"q": "pineapple", "accounts": "all"})
    assert {i["account_id"] for i in everything.json()["items"]} == {a, b, c}
    # Filter-only search is scoped too.
    items = browser.get("/api/v1/search", params={"unread": "1"}).json()["items"]
    assert {i["account_id"] for i in items} == {a, b}
    # The page shows the saved scope.
    html = browser.get("/ui/search", params={"q": "pineapple"}).text
    shown = {int(x) for x in re.findall(r'data-account-id="(\d+)"', html)}
    assert shown == {a, b}
    r = browser.get("/api/v1/search", params={"q": "x", "accounts": ""})
    assert r.status_code == 400


def test_search_api_paging_filters_and_validation(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    seed(app, n=1, per=5)
    first = browser.get("/api/v1/search", params={"q": "pineapple", "limit": 2}).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    assert first["server_items"] is None
    item = first["items"][0]
    assert {"text": "pineapple", "match": True} in item["subject_segments"]
    assert item["source"] == "local" and item["rank"] < 0
    seen = [i["id"] for i in first["items"]]
    cursor = first["next_cursor"]
    while cursor:
        page = browser.get(
            "/api/v1/search", params={"q": "pineapple", "limit": 2, "cursor": cursor}
        ).json()
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
    assert len(seen) == len(set(seen)) == 5

    def count(**params: str) -> int:
        r = browser.get("/api/v1/search", params={"q": "pineapple", **params})
        assert r.status_code == 200, r.text
        return len(r.json()["items"])

    assert count(after="2026-03-01T10:30:00Z") == 2  # 12:00 and 11:00
    assert count(before="2026-03-01T10:00:00") == 2  # naive means UTC
    assert count(after="2026-03-01", before="2026-03-02") == 5
    assert count(folder="inbox") == 5
    assert count(folder="sent") == 0
    assert count(**{"from": "SENDER@example"}) == 5
    assert count(to="nobody") == 0
    assert count(attachment_type="pdf") == 0
    assert count(has_attachment="true") == 0
    for bad in (
        {"after": "yesterday"},
        {"folder": "nope"},
        {"tags": "a,b"},
        {"tags": "0"},
        {"attachment_type": "%%%"},
        {"cursor": "nope"},
        {"limit": "0"},
    ):
        r = browser.get("/api/v1/search", params={"q": "x", **bad})
        assert r.status_code in (400, 422), (bad, r.text)


def test_search_api_tags_filter(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    seed(app, n=1, per=3)
    with app.state.mh.sessions() as s, s.begin():
        t1 = Tag(name="A", name_key="a", color="#112233", created_at=T0)
        t2 = Tag(name="B", name_key="b", color="#445566", created_at=T0)
        s.add_all([t1, t2])
        s.flush()
        from sqlalchemy import select

        from mailhub.storage.models import Message

        m1, m2, _ = s.scalars(select(Message.id).order_by(Message.id)).all()
        s.add_all(
            [
                MessageTag(message_id=m1, tag_id=t1.id, created_at=T0),
                MessageTag(message_id=m1, tag_id=t2.id, created_at=T0),
                MessageTag(message_id=m2, tag_id=t1.id, created_at=T0),
            ]
        )
        tags = (t1.id, t2.id)
    one = browser.get("/api/v1/search", params={"tags": str(tags[0])}).json()["items"]
    assert {i["id"] for i in one} == {m1, m2}
    both = browser.get("/api/v1/search", params={"tags": f"{tags[0]},{tags[1]}"}).json()
    assert [i["id"] for i in both["items"]] == [m1]
    html = browser.get("/ui/search", params={"tags": str(tags[1])}).text
    assert f'name="tags" value="{tags[1]}" checked' in html
    assert f'data-message-id="{m1}"' in html and f'data-message-id="{m2}"' not in html


def test_t_srch_05_ui_local_results_at_once_and_server_banner(
    app, browser: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    a, b = seed(app, n=2, per=1)
    slow = SlowWorker()
    app.state.mh.sync.workers[a] = slow
    app.state.mh.sync.workers[b] = SlowWorker(delay=0)
    monkeypatch.setattr(search_api, "SERVER_TIMEOUT", 2.0)

    started = time.monotonic()
    r = browser.get("/ui/search", params={"q": "pineapple"})
    elapsed = time.monotonic() - started
    assert r.status_code == 200
    # The page never waits for a server: well under the 2 s server timeout, with room for
    # slow CI runners.
    assert elapsed < 1.5
    assert slow.queries == []
    html = r.text
    assert html.count('class="msg-row search-hit') == 2
    assert "<mark>pineapple</mark>" in html
    assert 'hx-get="/ui/reader/' in html and 'hx-target="#reader"' in html
    assert '<section id="reader"' in html
    assert 'id="account-picker" hx-get="/ui/accounts/picker"' in html
    placeholder = re.search(r'<div id="server-results"[^>]*>', html)
    assert placeholder is not None
    assert 'hx-trigger="load"' in placeholder.group(0)
    server_url = re.search(r'hx-get="([^"]+)"', placeholder.group(0))
    assert server_url is not None and server_url.group(1).startswith(
        "/ui/search/server?q=pineapple"
    )
    results_tag = re.search(r'<section id="search-results"[^>]*>', html)
    assert results_tag is not None
    assert 'hx-trigger="scope-changed from:body"' in results_tag.group(0)
    assert 'hx-disinherit="*"' in results_tag.group(0)

    started = time.monotonic()
    frag = browser.get(server_url.group(1).replace("&amp;", "&"))
    elapsed = time.monotonic() - started
    assert frag.status_code == 200
    assert 1.9 < elapsed < 5
    assert "Server search unavailable for acct0@example.org" in frag.text
    assert "acct1@example.org" not in frag.text
    assert slow.queries[0].text == ("pineapple",)

    api = browser.get("/api/v1/search", params={"q": "pineapple", "server": "1"}).json()
    assert len(api["items"]) == 2
    assert api["server_items"] == []
    assert [u["account_id"] for u in api["server_unavailable"]] == [a]


def test_search_server_fragment_shows_server_hits(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    (a,) = seed(app, n=1, per=1)
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        folder = s.query(Folder).filter_by(account_id=a).one()
        extra = add_message(s, folder, subject="mango (server only)", date=T0)
        extra_id = extra.id
    app.state.mh.sync.workers[a] = SlowWorker(delay=0, hits=[extra_id])
    frag = browser.get("/ui/search/server", params={"q": "pineapple"}).text
    assert "More results from the server" in frag
    assert f'data-message-id="{extra_id}"' in frag and 'data-source="server"' in frag
    assert "unavailable" not in frag
    bad = browser.get("/ui/search/server", params={"q": "x", "after": "bad"})
    assert bad.status_code == 200 and "search-hit" not in bad.text


def test_search_pages_fragments_paging_and_escaping(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    seed(app, n=1, per=60, word="<script>kiwi</script>")
    page = browser.get("/ui/search", params={"q": "kiwi"})
    assert "<script>kiwi" not in page.text
    assert "&lt;script&gt;<mark>kiwi</mark>&lt;/script&gt;" in page.text
    more = re.search(r'class="load-more" hx-get="([^"]+)"', page.text)
    assert more is not None
    rows = browser.get(more.group(1).replace("&amp;", "&"), headers={"HX-Request": "true"})
    assert rows.text.count("search-hit") == 10
    assert "<section" not in rows.text

    frag = browser.get(
        "/ui/search/results", params={"q": "kiwi", "unread": "on"}, headers={"HX-Request": "true"}
    )
    assert frag.text.lstrip().startswith('<section id="search-results"')
    assert frag.headers["HX-Push-Url"] == "/ui/search?q=kiwi&unread=1"
    htmx_page = browser.get("/ui/search", params={"q": "kiwi"}, headers={"HX-Request": "true"})
    assert htmx_page.text.lstrip().startswith('<section id="search-results"')

    err = browser.get("/ui/search", params={"q": "kiwi", "after": "soon"})
    assert err.status_code == 200 and 'role="alert"' in err.text
    empty = browser.get("/ui/search").text
    assert "Type words to search" in empty and 'id="server-results"' not in empty
    none = browser.get("/ui/search", params={"q": "zzzunknown"}).text
    assert "No messages match" in none
    # Filter-only search: results, but no server placeholder (no words to send).
    only = browser.get("/ui/search", params={"unread": "1", "folder": "inbox"}).text
    assert "search-hit" in only and 'id="server-results"' not in only
    assert '<option value="inbox" selected>' in only
