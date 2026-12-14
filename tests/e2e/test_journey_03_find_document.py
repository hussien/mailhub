"""Journey 3 (Sprint 4): find a document. Two accounts; search "invoice March" with "has
attachment" and type PDF, open the PDF preview, download it, then search again while one
account's server search times out: the local results are still shown, with a banner."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import mailhub.web.api.search as search_api
from tests.e2e.conftest import LiveApp
from tests.e2e.test_s2_inbox import _add_account, _wait_for_messages
from tests.e2e.test_s4_attachments import open_viewer, raw_mail, wait_pdf_ready
from tests.fixtures.pdf import make_pdf
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e

WORK_PDF = make_pdf([["Invoice 1042", "March services", "Total: 120.00"]])
HOME_PDF = make_pdf([["Invoice 77", "March delivery", "Total: 35.50"]])
QUERY = "/ui/search?q=invoice+March&has_attachment=1&attachment_type=pdf"


@pytest.fixture
def mail(live_app: LiveApp, greenmail: GreenMail) -> dict[str, int]:
    now = datetime.now(UTC).replace(microsecond=0)
    work, home = greenmail.new_mailbox(), greenmail.new_mailbox()
    greenmail.append(
        work,
        raw_mail(
            "Invoice for March",
            "Billing <billing@example.com>",
            now - timedelta(hours=1),
            [("invoice-1042.pdf", "application/pdf", WORK_PDF)],
        ),
    )
    greenmail.append(
        work,
        raw_mail("Invoice March reminder", "Billing <billing@example.com>", now, [], "No file."),
    )
    greenmail.append(
        home,
        raw_mail(
            "March invoice",
            "Shop <orders@example.net>",
            now - timedelta(days=2),
            [("invoice-77.pdf", "application/pdf", HOME_PDF)],
        ),
    )
    greenmail.append(
        home, raw_mail("Lunch in March", "Dana <dana@example.net>", now, [], "No invoice here")
    )
    ids = {
        "work": _add_account(live_app, work, "Work", "#e11d48"),
        "home": _add_account(live_app, home, "Home", "#16a34a"),
    }
    _wait_for_messages(live_app, 4)
    return ids


def test_journey_03_find_document(  # type: ignore[no-untyped-def]
    page, live_app: LiveApp, mail, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page.goto(live_app.base_url + QUERY)
    hits = page.locator("#search-results .search-hit")
    hits.first.wait_for()
    assert sorted(hits.locator(".subject-text").all_inner_texts()) == [
        "Invoice for March",
        "March invoice",
    ]
    page.locator("#server-results:not([aria-busy])").wait_for(state="attached")

    # Open the Work hit: the reader lists its PDF, the viewer draws it.
    hits.filter(has_text="Invoice for March").locator(".msg-open").click()
    page.locator("#reader [data-att-links] [data-att-view]", has_text="invoice-1042.pdf").wait_for()
    dialog = open_viewer(page, "invoice-1042.pdf")
    wait_pdf_ready(dialog)
    assert dialog.locator("[data-pdf-count]").inner_text() == "1 page"
    assert dialog.locator("canvas.att-pdf-page").count() == 1

    with page.expect_download() as dl:
        dialog.locator("[data-att-download]").click()
    saved = tmp_path / dl.value.suggested_filename
    dl.value.save_as(saved)
    assert saved.name == "invoice-1042.pdf"
    assert saved.read_bytes() == WORK_PDF
    page.keyboard.press("Escape")
    page.locator("#att-dialog[open]").wait_for(state="detached")

    # The Home account's server stops answering searches: local results stay, with a banner.
    async def hang(*_: Any) -> list[int]:
        await asyncio.sleep(30)
        return []

    monkeypatch.setattr(search_api, "SERVER_TIMEOUT", 1.0)
    worker = live_app.app.state.mh.sync.worker(mail["home"])
    monkeypatch.setattr(worker, "server_search", hang)
    page.goto(live_app.base_url + QUERY)
    hits.first.wait_for()
    assert hits.count() == 2  # at once, before the server search ends
    banner = page.locator("#server-results .banner")
    banner.wait_for(timeout=15_000)
    assert "Server search unavailable for" in banner.inner_text()
    assert "Home" in banner.inner_text() or "@" in banner.inner_text()
    assert hits.count() == 2
    # The PDF found before still opens from the results after the timeout.
    hits.filter(has_text="March invoice").locator(".msg-open").click()
    dialog = open_viewer(page, "invoice-77.pdf")
    wait_pdf_ready(dialog)
