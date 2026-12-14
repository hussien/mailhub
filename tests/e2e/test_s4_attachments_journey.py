"""Sprint 4 journey across the three feature groups after merging (backend, viewer, Outlook copies).

Two IMAP accounts and one Outlook-on-the-web account. The automatic prefetch fills the
attachments page without opening any mail; the page follows the account picker; a PDF opens
in the viewer from the attachments page and from the reader (and downloads); the reader keeps
working after the dialog closes; the Outlook copy's file is listed read-only with "Open in
Outlook".
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from mailhub.domain.scope import AccountScope
from mailhub.domain.web_mail import parse_batch
from mailhub.storage.models import Attachment
from mailhub.storage.repos import SettingsRepo
from tests.e2e.conftest import LiveApp
from tests.e2e.test_s2_inbox import _add_account, _wait_for_messages
from tests.e2e.test_s4_attachments import close_viewer, open_viewer, raw_mail, wait_pdf_ready
from tests.fixtures.pdf import make_pdf
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e


def _wait_rows(live: LiveApp, n: int) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with live.app.state.mh.sessions() as s:
            if (s.scalar(select(func.count()).select_from(Attachment)) or 0) >= n:
                return
        time.sleep(0.1)
    raise AssertionError(f"fewer than {n} attachment rows after the automatic prefetch")


def _scope(live: LiveApp, scope: AccountScope) -> None:
    with live.app.state.mh.sessions() as s, s.begin():
        SettingsRepo(s).set_active_scope(scope)


def _outlook_copy(live: LiveApp) -> int:
    mh = live.app.state.mh
    wid = mh.web.add(name="Uni", email="me@uni.example", preset="m365").id
    batch = parse_batch(
        {
            "folder": "inbox",
            "source": "json",
            "messages": [
                {
                    "remote_id": "i1",
                    "conversation_id": "c1",
                    "open_id": "i1",
                    "subject": "Committee minutes",
                    "from": {"name": "Chair", "email": "chair@uni.example"},
                    "date": datetime.now(UTC).isoformat(),
                    "preview": "minutes attached",
                    "is_read": False,
                    "attachments": [
                        {
                            "name": "minutes.docx",
                            "size": 12000,
                            "content_type": "application/vnd.openxmlformats-officedocument."
                            "wordprocessingml.document",
                            "ref": "ATT-REF-1",
                        }
                    ],
                }
            ],
        }
    )
    mh.web_mail.ingest(wid, batch)
    return int(wid)


def test_s4_journey_attachments_across_features(  # type: ignore[no-untyped-def]
    page, live_app: LiveApp, greenmail: GreenMail
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    work, home = greenmail.new_mailbox(), greenmail.new_mailbox()
    pdf = make_pdf([["Invoice March", "Total due: 120.00"]])
    greenmail.append(
        work,
        raw_mail(
            "Invoice March",
            "Billing <billing@example.com>",
            now - timedelta(hours=1),
            [("invoice-march.pdf", "application/pdf", pdf)],
        ),
    )
    greenmail.append(
        home,
        raw_mail(
            "Trip photos",
            "Friend <friend@example.net>",
            now - timedelta(hours=2),
            [("notes.txt", "text/plain", b"pack light <b>not bold</b>")],
        ),
    )
    work_id = _add_account(live_app, work, "Work", "#e11d48")
    _add_account(live_app, home, "Home", "#16a34a")
    _wait_for_messages(live_app, 2)
    _wait_rows(live_app, 2)  # no mail opened: the prefetch listed both
    web_id = _outlook_copy(live_app)

    # All accounts: all three files, the Outlook one marked read-only.
    page.goto(f"{live_app.base_url}/ui/attachments")
    listing = page.locator("main")
    for name in ("invoice-march.pdf", "notes.txt", "minutes.docx"):
        listing.get_by_text(name).first.wait_for()

    # The Outlook copy's file stays with Outlook.
    open_viewer(page, "minutes.docx")
    dialog = page.locator("#att-dialog[open]")
    dialog.get_by_text("This file is with Outlook").wait_for()
    assert dialog.get_by_role("link", name="Open in Outlook").count() == 1
    close_viewer(page)

    # Only the Work account: only its file (scope applies to the attachments page too).
    _scope(live_app, AccountScope.of(work_id))  # as the account picker saves it
    page.goto(f"{live_app.base_url}/ui/attachments")
    page.get_by_text("invoice-march.pdf").first.wait_for()
    assert page.get_by_text("notes.txt").count() == 0
    assert page.get_by_text("minutes.docx").count() == 0
    assert web_id != work_id

    # The PDF opens in the viewer from the attachments page.
    dialog = open_viewer(page, "invoice-march.pdf")
    wait_pdf_ready(dialog)
    close_viewer(page)

    _scope(live_app, AccountScope.all())

    # And from the reader.
    page.goto(f"{live_app.base_url}/")
    page.locator("#message-list .msg-row", has_text="Invoice March").locator(".msg-open").click()
    page.locator("#reader .reader-subject", has_text="Invoice March").wait_for()
    page.locator("#reader [data-att-links]").wait_for()
    dialog = open_viewer(page, "invoice-march.pdf")
    wait_pdf_ready(dialog)
    with page.expect_download() as dl:
        dialog.get_by_role("link", name="Download").first.click()
    assert dl.value.suggested_filename == "invoice-march.pdf"
    close_viewer(page)
    # The reader is still live after the dialog: the text file's viewer shows escaped source.
    page.locator("#message-list .msg-row", has_text="Trip photos").locator(".msg-open").click()
    page.locator("#reader .reader-subject", has_text="Trip photos").wait_for()
    page.locator("#reader [data-att-links]").wait_for()
    dialog = open_viewer(page, "notes.txt")
    dialog.get_by_text("<b>not bold</b>").wait_for()
    close_viewer(page)
