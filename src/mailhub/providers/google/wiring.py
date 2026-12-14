"""How the app builds Google objects for one account.

``config`` is the account's connection settings (``Account.config``: ``client_id`` and
``email``, no secrets); ``secret`` is the serialized token store from the SecretStore;
``persist`` writes an updated token store back. ``client_secret`` is the Google Cloud client
secret, read from the SecretStore by the caller (``web/providers.py``), never from the DB.
``transport`` is None in production and an in-process fake in tests (it must also work as a
blocking transport, like ``httpx.MockTransport``, for token refreshes in worker threads).
"""

from __future__ import annotations

from typing import Any

import httpx

from mailhub.clock import Clock
from mailhub.domain.errors import ValidationError
from mailhub.domain.oauth import BearerTokens, Persist
from mailhub.providers.base import MailProvider
from mailhub.providers.google.gmail import GmailProvider
from mailhub.providers.google.oauth import GoogleTokens


def sync_transport(transport: httpx.AsyncBaseTransport | None) -> httpx.BaseTransport | None:
    """The blocking side of an injected transport (None: the real network)."""
    if transport is None:
        return None
    if isinstance(transport, httpx.BaseTransport):
        return transport
    raise TypeError("the injected HTTP transport must also be a blocking transport")


def google_tokens(
    config: dict[str, Any],
    secret: str,
    persist: Persist | None,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    client_secret: str = "",
    clock: Clock | None = None,
) -> BearerTokens:
    return GoogleTokens(
        str(config.get("client_id") or ""),
        client_secret,
        secret,
        persist,
        transport=sync_transport(transport),
        clock=clock,
    )


def gmail_provider(
    config: dict[str, Any],
    tokens: BearerTokens,
    transport: httpx.AsyncBaseTransport | None = None,
    **options: Any,
) -> MailProvider:
    return GmailProvider(tokens, transport=transport, **options)


async def check_gmail(
    config: dict[str, Any],
    tokens: BearerTokens,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str | None:
    """Test that the mailbox answers (``users.getProfile``) and is the expected one."""
    provider = GmailProvider(tokens, transport=transport)
    try:
        profile = await provider.profile()
    finally:
        await provider.close()
    expected = str(config.get("email") or "").lower()
    got = str(profile.get("emailAddress") or "").lower()
    if expected and got and expected != got:
        raise ValidationError(f"Gmail answered for {got}, not for {expected}")
    return None
