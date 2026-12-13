"""E2E journey 2, tag part (Sprint 3): morning triage.

Select the Work group (two of three accounts), open unread mail, tag two messages Urgent (one
of them a single reply in a thread), flag one. The tag filter then shows exactly those two
messages. Creating a task from a message joins this journey in Sprint 6.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from mailhub.storage.models import Message
from tests.e2e.conftest import TOKEN, LiveApp
from tests.e2e.test_s2_inbox import _add_account, _wait_for_messages
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e


def _mail(subject: str, mid: str, when: datetime, refs: list[str] | None = None) -> bytes:
    m = EmailMessage()
    m["From"] = "Colleague <colleague@example.com>"
    m["To"] = "me@local.test"
    m["Subject"] = subject
    m["Date"] = format_datetime(when)
    m["Message-ID"] = mid
    if refs:
        m["In-Reply-To"] = refs[-1]
        m["References"] = " ".join(refs)
    m.set_content(f"Body of {subject}")
    return m.as_bytes()


def _api(live: LiveApp, method: str, path: str, body: object = None) -> Any:
    r = httpx.request(
        method,
        f"{live.base_url}{path}",
        headers={"Authorization": f"Bearer {TOKEN}"},
        json=body,
    )
    assert r.is_success, (r.status_code, r.text)
    return r.json() if r.content else None


def _ids(live: LiveApp) -> dict[str, int]:
    with live.app.state.mh.sessions() as s:
        return {m.message_id_header: m.id for m in s.scalars(select(Message))}


def _row_ids(page: Any) -> set[int]:
    return {
        int(x)
        for x in page.locator("#message-list .msg-row").evaluate_all(
            "rows => rows.map(r => r.dataset.messageId)"
        )
    }


def _open(page: Any, mid: int) -> Any:
    page.locator(f'#message-list .msg-row[data-message-id="{mid}"] .msg-open').click()
    reader = page.locator(f'#reader article.reader[data-message-id="{mid}"]')
    reader.wait_for()
    return reader


def test_journey_02_morning_triage_tag_part(page, live_app: LiveApp, greenmail: GreenMail) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC).replace(microsecond=0)
    work, lab, home = greenmail.new_mailbox(), greenmail.new_mailbox(), greenmail.new_mailbox()
    greenmail.append(work, _mail("Grant report due", "<j2-grant@x>", now - timedelta(hours=1)))
    thread = ["<j2-t0@x>", "<j2-t1@x>", "<j2-t2@x>", "<j2-t3@x>"]
    for i, mid in enumerate(thread):
        subject = "Lab schedule" if i == 0 else "Re: Lab schedule"
        greenmail.append(lab, _mail(subject, mid, now - timedelta(hours=8 - i), thread[:i] or None))
    greenmail.append(home, _mail("Weekend plans", "<j2-home@x>", now - timedelta(minutes=30)))

    a = _add_account(live_app, work, "Work mail", "#3b82f6")
    b = _add_account(live_app, lab, "Lab", "#d55e00")
    c = _add_account(live_app, home, "Home", "#009e73")
    _wait_for_messages(live_app, 6)
    ids = _ids(live_app)
    grant, reply2, home_msg = ids["<j2-grant@x>"], ids["<j2-t2@x>"], ids["<j2-home@x>"]
    _api(live_app, "POST", "/api/v1/account-groups", {"name": "Work", "account_ids": [a, b]})

    # 1. Pick the Work group: Home's mail leaves the list.
    page.goto(f"{live_app.base_url}/")
    page.locator(f'#message-list .msg-row[data-message-id="{home_msg}"]').wait_for()
    page.locator(".group-chip[data-group='Work']").click()
    page.wait_for_function(
        f"() => !document.querySelector('#message-list .msg-row[data-message-id=\"{home_msg}\"]')"
    )
    assert _api(live_app, "GET", "/api/v1/scope")["accounts"] == f"{a},{b}"
    assert c not in {r["account_id"] for r in _api(live_app, "GET", "/api/v1/messages")["items"]}

    # 2. Open the grant mail (unread), tag it Urgent (new tag), flag it.
    reader = _open(page, grant)
    reader.locator("summary.reader-tag").click()
    reader.locator('.tag-new-form input[name="name"]').fill("Urgent")
    reader.locator(".tag-new-form button[type=submit]").click()
    page.locator('#reader .reader-tags .tag-chip[aria-label="Tag: Urgent"]').wait_for()
    page.locator("#reader .reader-flag").click()
    page.locator('#reader .reader-flag[aria-pressed="true"]').wait_for()

    # 3. Open one reply in the lab thread and tag only that reply with the existing tag.
    reader = _open(page, reply2)
    reader.locator("summary.reader-tag").click()
    reader.locator(".tag-toggle", has_text="Urgent").click()
    page.locator(
        f'#reader article.reader[data-message-id="{reply2}"] .reader-tags '
        '.tag-chip[aria-label="Tag: Urgent"]'
    ).wait_for()
    for other in thread:
        if ids[other] != reply2:
            assert (
                page.locator(f'#reader [data-thread-message="{ids[other]}"] .tag-chip').count() == 0
            )

    # 4. The Urgent filter shows exactly those two messages.
    side = page.locator("#tag-sidebar [data-tag-filter]", has_text="Urgent")
    side.wait_for()
    side.click()
    page.wait_for_function("() => document.querySelectorAll('#message-list .msg-row').length === 2")
    assert _row_ids(page) == {grant, reply2}
    state = {
        m["id"]: m
        for m in _api(live_app, "GET", f"/api/v1/messages?tags={_urgent(live_app)}")["items"]
    }
    assert set(state) == {grant, reply2}
    assert state[grant]["is_flagged"] and state[grant]["is_read"]
    assert state[reply2]["is_read"] and not state[reply2]["is_flagged"]


def _urgent(live: LiveApp) -> int:
    return next(t["id"] for t in _api(live, "GET", "/api/v1/tags") if t["name"] == "Urgent")
