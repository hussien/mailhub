"""Sprint 3 tags in the browser: T-TAG-02 (tag one reply of a thread from the reader; the
conversation shows it in aggregate; the sidebar tag filter returns exactly that reply), plus the
bulk Tag control and combining two tag filters."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from mailhub.storage.models import Message, MessageTag, Tag
from tests.e2e.conftest import TOKEN, LiveApp
from tests.e2e.test_s2_inbox import _add_account, _wait_for_messages
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e


def _thread() -> list[bytes]:
    """An original message and four replies, each referencing all earlier ones."""
    now = datetime.now(UTC).replace(microsecond=0)
    ids = [f"<t-tag-02-{i}@e2e.test>" for i in range(5)]
    out = []
    for i, mid in enumerate(ids):
        m = EmailMessage()
        m["From"] = f"Person {i} <p{i}@example.com>"
        m["To"] = "me@local.test"
        m["Subject"] = "Launch plan" if i == 0 else "Re: Launch plan"
        m["Date"] = format_datetime(now - timedelta(hours=10 - i))
        m["Message-ID"] = mid
        if i:
            m["In-Reply-To"] = ids[i - 1]
            m["References"] = " ".join(ids[:i])
        m.set_content("Original" if i == 0 else f"Reply number {i}")
        out.append(m.as_bytes())
    return out


def _ids(live: LiveApp) -> dict[str, int]:
    with live.app.state.mh.sessions() as s:
        return {m.message_id_header: m.id for m in s.scalars(select(Message))}


def _tag_rows(live: LiveApp) -> set[tuple[int, str]]:
    with live.app.state.mh.sessions() as s:
        return {
            (mid, name)
            for mid, name in s.execute(
                select(MessageTag.message_id, Tag.name).join(Tag, Tag.id == MessageTag.tag_id)
            )
        }


def _row_ids(page: Any) -> list[int]:
    return [
        int(x)
        for x in page.locator("#message-list .msg-row").evaluate_all(
            "rows => rows.map(r => r.dataset.messageId)"
        )
    ]


def test_t_tag_02_tag_one_reply_from_reader(page, live_app: LiveApp, greenmail: GreenMail) -> None:  # type: ignore[no-untyped-def]
    box = greenmail.new_mailbox()
    for raw in _thread():
        greenmail.append(box, raw, when=datetime.now(UTC))
    _add_account(live_app, box, "Work", "#e11d48")
    _wait_for_messages(live_app, 5)
    by_msgid = _ids(live_app)
    replies = [by_msgid[f"<t-tag-02-{i}@e2e.test>"] for i in range(1, 5)]
    reply3 = replies[2]

    page.goto(f"{live_app.base_url}/")
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length === 5")
    page.wait_for_timeout(300)  # let the SSE connection open

    # Open reply 3 and tag it "Urgent" with the reader's Tag control (new tag).
    page.locator(f'#message-list .msg-row[data-message-id="{reply3}"] .msg-open').click()
    reader = page.locator(f'#reader article.reader[data-message-id="{reply3}"]')
    reader.wait_for()
    reader.locator("summary.reader-tag").click()
    reader.locator('.tag-new-form input[name="name"]').fill("Urgent")
    reader.locator(".tag-new-form button[type=submit]").click()
    header_chip = page.locator('#reader .reader-tags .tag-chip[aria-label="Tag: Urgent"]')
    header_chip.wait_for()
    assert _tag_rows(live_app) == {(reply3, "Urgent")}

    # Chip colour and contrast come from the palette; the conversation shows it in aggregate.
    bg = header_chip.evaluate("e => getComputedStyle(e).backgroundColor")
    assert bg not in ("rgba(0, 0, 0, 0)", "transparent")
    agg = page.locator('#reader .thread-tags .tag-chip-aggregate[aria-label*="Urgent"]')
    assert agg.count() == 1
    agg_bg = agg.evaluate("e => getComputedStyle(e).backgroundColor")
    assert agg_bg != bg  # visually distinct (lighter) from a chip on this exact message
    assert page.locator(f'#reader [data-thread-message="{reply3}"] .tag-chip').count() == 1
    for other in replies:
        if other != reply3:
            assert page.locator(f'#reader [data-thread-message="{other}"] .tag-chip').count() == 0

    # The list reloads on tags-changed: only reply 3's row has the chip.
    page.locator(f'#message-list .msg-row[data-message-id="{reply3}"] .tags .tag-chip').wait_for()
    assert page.locator("#message-list .msg-row .tags .tag-chip").count() == 1

    # Reply 1 in the reader: no chip of its own, but the conversation aggregate shows Urgent.
    page.locator(f'#message-list .msg-row[data-message-id="{replies[0]}"] .msg-open').click()
    page.locator(f'#reader article.reader[data-message-id="{replies[0]}"]').wait_for()
    assert page.locator("#reader .reader-tags .tag-chip").count() == 0
    assert (
        page.locator('#reader .thread-tags .tag-chip-aggregate[aria-label*="Urgent"]').count() == 1
    )

    # Sidebar filter: exactly that reply.
    side = page.locator("#tag-sidebar [data-tag-filter]", has_text="Urgent")
    side.wait_for()
    assert side.locator(".count").inner_text() == "1"
    side.click()
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length === 1")
    assert _row_ids(page) == [reply3]
    page.wait_for_function(
        "document.querySelector('#tag-sidebar [data-tag-filter][aria-pressed=\"true\"]')"
        "?.textContent.includes('Urgent')"
    )
    r = httpx.get(
        f"{live_app.base_url}/api/v1/messages",
        params={"accounts": "all", "tags": str(dict((n, t) for t, n in _tags(live_app))["Urgent"])},
        headers={"Authorization": f"Bearer {TOKEN}"},
        timeout=10,
    )
    assert [m["id"] for m in r.json()["items"]] == [reply3]

    # Clear the filter, bulk-tag replies 3 and 4 "Later", then combine both tag filters.
    side.click()
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length === 5")
    for mid in (reply3, replies[3]):
        page.locator(f'#message-list .msg-row[data-message-id="{mid}"] input[name="ids"]').check()
    page.locator("#message-list .bulk-tag-menu summary").click()
    page.locator('#message-list input[name="new_tag"]').fill("Later")
    page.locator('#message-list [data-bulk-action="tag"]').click()
    page.locator("#message-list .banner.ok", has_text="Tagged 2 messages").wait_for()
    later = page.locator("#tag-sidebar [data-tag-filter]", has_text="Later")
    later.wait_for()
    page.wait_for_function(
        "[...document.querySelectorAll('#tag-sidebar [data-tag-filter] .count')]"
        ".map(e => e.textContent).join(',') === '2,1'"
    )
    later.click()
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length === 2")
    page.locator("#tag-sidebar [data-tag-filter]", has_text="Urgent").click()
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length === 1")
    assert _row_ids(page) == [reply3]
    assert page.locator("#message-list .tag-active-filter .tag-filter-remove").count() == 2


def _tags(live: LiveApp) -> list[tuple[int, str]]:
    with live.app.state.mh.sessions() as s:
        return [(t.id, t.name) for t in s.scalars(select(Tag))]


def test_tag_management_page_and_escaping(page, live_app: LiveApp) -> None:  # type: ignore[no-untyped-def]
    page.goto(f"{live_app.base_url}/ui/tags")
    form = page.locator("form.tag-create")
    form.locator('input[name="name"]').fill("<img src=x onerror=alert(1)>")
    form.locator(".tag-swatch-choice").nth(4).click()
    form.locator("button[type=submit]").click()
    item = page.locator(".tag-item").first
    item.wait_for()
    chip = item.locator(".tag-chip")
    assert chip.inner_text() == "<img src=x onerror=alert(1)>"
    assert page.locator("img[src=x]").count() == 0
    assert chip.evaluate("e => getComputedStyle(e).backgroundColor") == "rgb(21, 128, 61)"

    # Rename and recolour, then delete with the usage warning.
    item.locator('input[name="name"]').fill("Renamed")
    item.locator(".tag-swatch-choice").nth(7).click()
    item.locator("button[type=submit]", has_text="Save").click()
    page.locator(".tag-item .tag-chip", has_text="Renamed").wait_for()
    color = page.locator(".tag-item .tag-chip").evaluate("e => getComputedStyle(e).backgroundColor")
    assert color == "rgb(29, 78, 216)"
    page.locator(".tag-item .tag-delete").click()
    page.locator(".tag-confirm", has_text="not used on any message").wait_for()
    page.locator(".tag-confirm button.danger").click()
    page.locator(".tag-manager .banner.ok", has_text="Deleted tag").wait_for()
    assert page.locator(".tag-item").count() == 0


def test_inbox_rows_show_source_account_chip_and_stripe(
    page, live_app: LiveApp, greenmail: GreenMail
) -> None:  # type: ignore[no-untyped-def]
    box = greenmail.new_mailbox()
    greenmail.append(box, _thread()[0])
    _add_account(live_app, box, "Concordia", "#d55e00")
    _wait_for_messages(live_app, 1)
    page.goto(f"{live_app.base_url}/")
    row = page.locator("#message-list .msg-row").first
    row.wait_for()
    chip = row.locator(".acct-chip")
    assert chip.inner_text() == "Concordia"
    shadow = row.evaluate("e => getComputedStyle(e).boxShadow")
    assert "rgb(213, 94, 0)" in shadow and "4px" in shadow
