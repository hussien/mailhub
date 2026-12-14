"""Runs every contract test once per mail adapter. A backend whose adapter is not built yet
is skipped with its reason, never silently."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.contract.backends import ImapBackend, MailBackend
from tests.greenmail import GreenMail, start_greenmail
from tests.integration.conftest import Sleeps, hub

BACKENDS = ["imap", "gmail", "graph"]


@pytest.fixture(scope="session")
def greenmail() -> Iterator[GreenMail]:
    yield from start_greenmail()


def _gmail() -> MailBackend:
    try:
        from tests.contract.gmail_backend import GmailBackend  # type: ignore[import-not-found]
    except ImportError:
        pytest.skip("Gmail API adapter not built yet")
    return GmailBackend()  # type: ignore[no-any-return]


def _graph() -> MailBackend:
    try:
        from tests.contract.graph_backend import GraphBackend  # type: ignore[import-not-found]
    except ImportError:
        pytest.skip("Microsoft Graph adapter not built yet")
    return GraphBackend()  # type: ignore[no-any-return]


@pytest.fixture(params=BACKENDS)
def backend(request: pytest.FixtureRequest) -> MailBackend:
    if request.param == "imap":
        return ImapBackend(request.getfixturevalue("greenmail"))
    if request.param == "gmail":
        return _gmail()
    return _graph()


__all__ = ["Sleeps", "hub"]
