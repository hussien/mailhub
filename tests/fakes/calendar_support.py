"""Helpers for API-calendar tests: a fake token source, and a Gmail or Graph account made
directly in the database (the sign-in flows belong to the Gmail and Graph groups)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from mailhub.domain.errors import AuthExpired
from mailhub.security.secrets import SecretStore, new_secret_ref
from mailhub.storage.models import Account, AccountKind, AccountState
from tests.fixtures.factories import BASE_TIME


class StaticTokens:
    """``BearerTokens`` with a fixed token; ``expired`` makes it ask for a new sign-in."""

    def __init__(self, token: str = "fake-access-token") -> None:  # noqa: S107 - a fake
        self.token = token
        self.expired = False
        self.calls = 0

    def access_token(self, *, force_refresh: bool = False) -> str:
        self.calls += 1
        if self.expired:
            raise AuthExpired("sign in again")
        return self.token


def add_api_account(
    sessions: sessionmaker[Session],
    secrets: SecretStore,
    kind: AccountKind,
    email: str,
    name: str = "",
    *,
    state: AccountState = AccountState.IDLE,
) -> int:
    ref = new_secret_ref()
    secrets.set(ref, '{"refresh_token": "fake"}')
    with sessions() as s, s.begin():
        a = Account(
            kind=kind,
            email=email,
            display_name=name or email,
            color="#7c3aed",
            config={},
            secret_ref=ref,
            state=state,
            created_at=BASE_TIME,
        )
        s.add(a)
        s.flush()
        return int(a.id)


def use_fake_tokens(app: Any, tokens: StaticTokens) -> None:
    """Every API account of ``app`` gets ``tokens`` (instead of the real Google/Microsoft
    token sources, which belong to the other groups)."""
    app.state.mh.api.tokens_for = lambda account: tokens
