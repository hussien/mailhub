"""How the app builds Google objects for one account. Filled in by the Gmail feature group.

``config`` is the account's connection settings (``Account.config``, no secrets); ``secret`` is
the serialized token store from the SecretStore; ``persist`` writes an updated token store back.
``transport`` is None in production and an in-process fake in tests.
"""

from __future__ import annotations

from typing import Any

import httpx

from mailhub.domain.oauth import BearerTokens, Persist
from mailhub.providers.base import MailProvider


def google_tokens(
    config: dict[str, Any],
    secret: str,
    persist: Persist | None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> BearerTokens:
    raise NotImplementedError("Gmail feature group")


def gmail_provider(
    config: dict[str, Any],
    tokens: BearerTokens,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MailProvider:
    raise NotImplementedError("Gmail feature group")


async def check_gmail(
    config: dict[str, Any],
    tokens: BearerTokens,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str | None:
    """Test that the mailbox answers (a cheap call). Raises a MailhubError if not; returns a
    warning code when it works only in part."""
    raise NotImplementedError("Gmail feature group")
