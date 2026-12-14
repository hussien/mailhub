"""How the app builds Microsoft Graph objects for one account.

``config`` is the account's connection settings (``Account.config``, no secrets: ``client_id``,
``authority``, ``login``, ``email``); ``secret`` is the serialized MSAL token cache from the
SecretStore; ``persist`` writes an updated cache back. ``transport`` is None in production and an
in-process fake in tests; ``identity`` makes the MSAL token source (tests pass a fake).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, Protocol

import httpx

from mailhub.domain.microsoft import DEFAULT_AUTHORITY, GRAPH_SCOPES
from mailhub.domain.oauth import BearerTokens, Persist
from mailhub.providers.base import MailProvider
from mailhub.providers.graph.mail import GRAPH_BASE, GraphMailProvider, check_mailbox
from mailhub.providers.http import ApiClient


class GraphIdentity(Protocol):
    """Makes token sources (``providers.microsoft.oauth.MicrosoftIdentity`` or a test fake)."""

    def token_source(
        self,
        client_id: str,
        authority: str,
        username: str,
        cache: str,
        persist: Callable[[str], None] | None = None,
        *,
        scopes: Sequence[str] = ...,
    ) -> BearerTokens: ...


def _default_identity() -> GraphIdentity:
    from mailhub.providers.microsoft.oauth import MicrosoftIdentity

    return MicrosoftIdentity()


def graph_tokens(
    config: dict[str, Any],
    secret: str,
    persist: Persist | None,
    transport: httpx.AsyncBaseTransport | None = None,
    identity: GraphIdentity | None = None,
) -> BearerTokens:
    ident = identity if identity is not None else _default_identity()
    return ident.token_source(
        str(config.get("client_id") or ""),
        str(config.get("authority") or DEFAULT_AUTHORITY),
        str(config.get("login") or config.get("email") or ""),
        secret,
        persist,
        scopes=GRAPH_SCOPES,
    )


def graph_api(tokens: BearerTokens, transport: httpx.AsyncBaseTransport | None) -> ApiClient:
    return ApiClient(GRAPH_BASE, tokens, transport=transport, name="Microsoft Graph")


def graph_provider(
    config: dict[str, Any],
    tokens: BearerTokens,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MailProvider:
    return GraphMailProvider(graph_api(tokens, transport))


async def check_graph(
    config: dict[str, Any],
    tokens: BearerTokens,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str | None:
    """Test that the mailbox answers (GET /me, then the Inbox). Raises a MailhubError if not;
    returns a warning code when it works only in part (never, for now)."""
    api = graph_api(tokens, transport)
    try:
        await check_mailbox(api)
    finally:
        await api.close()
    return None
