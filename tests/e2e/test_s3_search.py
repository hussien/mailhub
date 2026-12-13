"""Sprint 3 search journeys: top-bar search with highlights and the reader (SRCH-1), Arabic
snippets shown right to left (T-SRCH-03), and the filter panel (SRCH-2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

import pytest

from tests.e2e.conftest import LiveApp
from tests.e2e.test_s2_inbox import _add_account, _wait_for_messages
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e

ARABIC_SUBJECT = "مَرْحَبًا بِكُمْ في التقرير"


def _raw(subject: str, sender: str, when: datetime, body: str) -> bytes:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = "me@local.test"
    m["Subject"] = subject
    m["Date"] = format_datetime(when)
    m["Message-ID"] = make_msgid(domain="e2e.test")
    m.set_content(body)
    return m.as_bytes()


@pytest.fixture
def mail(live_app: LiveApp, greenmail: GreenMail) -> dict[str, int]:
    now = datetime.now(UTC).replace(microsecond=0)
    work, home = greenmail.new_mailbox(), greenmail.new_mailbox()
    greenmail.append(
        work,
        _raw("Quarterly report", "Carol <carol@example.com>", now - timedelta(hours=2), "Q1"),
    )
    greenmail.append(
        work, _raw("Lunch", "Dave <dave@example.com>", now - timedelta(hours=1), "no match")
    )
    greenmail.append(
        home,
        _raw(ARABIC_SUBJECT, "سارة <sara@example.com>", now - timedelta(hours=3), "نص عربي"),
    )
    ids = {
        "work": _add_account(live_app, work, "Work", "#e11d48"),
        "home": _add_account(live_app, home, "Home", "#16a34a"),
    }
    _wait_for_messages(live_app, 3)
    return ids


def test_s3_search_top_bar_highlights_and_opens_reader(page, live_app: LiveApp, mail) -> None:  # type: ignore[no-untyped-def]
    page.goto(f"{live_app.base_url}/")
    box = page.locator('.topbar-search input[name="q"]')
    box.fill("repo")
    box.press("Enter")
    page.wait_for_url("**/ui/search?q=repo")
    rows = page.locator("#search-results .search-hit")
    rows.first.wait_for()
    assert rows.count() == 1
    row = rows.first
    assert row.locator(".subject mark").inner_text() == "report"
    assert row.locator(".subject-text").inner_text() == "Quarterly report"
    dot = row.locator(".dot").evaluate("e => getComputedStyle(e).backgroundColor")
    assert dot == "rgb(225, 29, 72)"
    assert page.locator('.topbar-search input[name="q"]').input_value() == "repo"
    assert page.locator('#search-filters input[name="q"]').input_value() == "repo"

    row.locator(".msg-open").click()
    page.locator("#reader").get_by_text("Quarterly report").first.wait_for()
    assert row.get_attribute("aria-selected") == "true"
    # The server search ran after the local results (GreenMail answers): no banner.
    page.locator("#server-results:not([aria-busy])").wait_for(state="attached")
    assert page.locator("#server-results .banner").count() == 0

    # A new query from the top bar on the search page keeps the filter form and URL in step.
    box = page.locator('.topbar-search input[name="q"]')
    box.fill("lunch")
    box.press("Enter")
    page.wait_for_function(
        "document.querySelector('#search-results .subject mark')?.textContent === 'Lunch'"
    )
    page.wait_for_url("**/ui/search?q=lunch")


def test_t_srch_03_arabic_snippet_renders_rtl(page, live_app: LiveApp, mail) -> None:  # type: ignore[no-untyped-def]
    page.goto(f"{live_app.base_url}/ui/search?q=مرحبا")
    row = page.locator("#search-results .search-hit").first
    row.wait_for()
    subject = row.locator(".subject-text")
    assert subject.get_attribute("dir") == "auto"
    assert subject.evaluate("e => getComputedStyle(e).direction") == "rtl"
    assert row.locator(".subject mark").inner_text() == "مَرْحَبًا"  # original, with tashkeel
    assert subject.inner_text() == ARABIC_SUBJECT
    assert row.locator(".snippet").get_attribute("dir") == "auto"
    # Another word of the subject, typed without its diacritics.
    page.goto(f"{live_app.base_url}/ui/search?q=بكم")
    page.locator("#search-results .search-hit").first.wait_for()


def test_s3_search_filters_update_results(page, live_app: LiveApp, mail) -> None:  # type: ignore[no-untyped-def]
    page.goto(f"{live_app.base_url}/ui/search?q=e")  # prefix of nothing useful
    page.locator("#search-filters").wait_for()
    page.locator('#search-filters input[name="q"]').fill("")
    page.locator('#search-filters input[name="from"]').fill("dave@")
    page.locator('#search-filters input[name="from"]').press("Enter")
    page.wait_for_function("document.querySelectorAll('#search-results .search-hit').length === 1")
    assert page.locator("#search-results .search-hit .from").inner_text() == "Dave"
    assert "from=dave%40" in page.url
    page.locator('#search-filters input[name="from"]').fill("")
    page.locator('#search-filters input[name="from"]').press("Enter")
    page.wait_for_function(
        "document.querySelector('#search-results .empty')?.textContent.includes('Type words')"
    )
