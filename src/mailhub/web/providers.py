"""Builds the mail provider and OAuth token source of an API account (Gmail API, Microsoft
Graph) by its kind. Part of the app's wiring: services never import providers, the app passes
these callables in.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from mailhub.clock import Clock
from mailhub.domain.errors import ValidationError
from mailhub.domain.google import CLIENT_SECRET_REF, ENV_CLIENT_SECRET
from mailhub.domain.oauth import BearerTokens
from mailhub.providers.base import MailProvider
from mailhub.providers.calendar_base import RemoteCalendars
from mailhub.providers.google import wiring as google
from mailhub.providers.google.calendar import GoogleCalendar
from mailhub.providers.graph import wiring as graph
from mailhub.providers.graph.calendar import GraphCalendar
from mailhub.security.secrets import SecretStore
from mailhub.storage.models import Account, AccountKind


class ApiProviders:
    def __init__(
        self,
        secrets: SecretStore,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        microsoft: graph.GraphIdentity | None = None,
    ) -> None:
        self._secrets = secrets
        # Makes Microsoft (MSAL) token sources for Graph accounts; None: the real MSAL.
        self.microsoft = microsoft
        # None in production; tests (and the E2E harness) route every API call to a fake.
        self.transport = transport
        self.google_env_secret = os.environ.get(ENV_CLIENT_SECRET, "")  # MAILHUB_GOOGLE_...
        self.clock: Clock | None = None  # the app's clock (token expiry); set by the app

    def tokens(
        self, kind: AccountKind, config: dict[str, Any], secret: str, ref: str | None
    ) -> BearerTokens:
        """A token source for an account's stored token store; refreshed stores are written
        back under ``ref`` (None: a store not saved yet, e.g. while testing a new sign-in)."""
        store = self._secrets

        def persist(value: str) -> None:
            if ref is not None:
                store.set(ref, value)

        save = persist if ref is not None else None
        if kind is AccountKind.GMAIL:
            return google.google_tokens(
                config,
                secret,
                save,
                self.transport,
                client_secret=self.google_client_secret(),
                clock=self.clock,
            )
        if kind is AccountKind.GRAPH:
            return graph.graph_tokens(config, secret, save, self.transport, self.microsoft)
        raise ValidationError(f"{kind.value} accounts do not use API sign-in")

    def google_client_secret(self) -> str:
        """The Google Cloud client secret: saved in the SecretStore, else the environment."""
        return self._secrets.get(CLIENT_SECRET_REF) or self.google_env_secret

    def tokens_for(self, account: Account) -> BearerTokens:
        """The token source of a stored API account (used by the calendar too)."""
        secret = self._secrets.get(account.secret_ref) or ""
        return self.tokens(account.kind, dict(account.config), secret, account.secret_ref)

    def provider(self, account: Account, secret: str) -> MailProvider:
        config = dict(account.config)
        tokens = self.tokens(account.kind, config, secret, account.secret_ref)
        if account.kind is AccountKind.GMAIL:
            return google.gmail_provider(config, tokens, self.transport)
        if account.kind is AccountKind.GRAPH:
            return graph.graph_provider(config, tokens, self.transport)
        raise ValidationError(f"{account.kind.value} accounts are not API accounts")

    async def check(self, kind: AccountKind, config: dict[str, Any], secret: str) -> str | None:
        """Test a new or renewed sign-in before it is stored (AccountService.api_tester)."""
        tokens = self.tokens(kind, config, secret, None)
        if kind is AccountKind.GMAIL:
            return await google.check_gmail(config, tokens, self.transport)
        if kind is AccountKind.GRAPH:
            return await graph.check_graph(config, tokens, self.transport)
        raise ValidationError(f"{kind.value} accounts do not use API sign-in")

    def calendars(self, account: Account) -> RemoteCalendars:
        """The Google Calendar or Graph calendar client of a stored API account (for
        ``CalendarService``); its token source is ``tokens_for`` (looked up on each call, so
        tests can replace it)."""
        tokens = self.tokens_for(account)
        if account.kind is AccountKind.GMAIL:
            return GoogleCalendar(tokens, transport=self.transport)
        if account.kind is AccountKind.GRAPH:
            return GraphCalendar(tokens, transport=self.transport)
        raise ValidationError(f"{account.kind.value} accounts have no API calendars")
