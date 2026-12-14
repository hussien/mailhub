"""Sprint 5: the MSAL token source is scope-aware (Graph accounts ask for Graph scopes, IMAP
accounts keep the Outlook scopes) and ``force_refresh`` gets a new access token from the refresh
token after a 401 (``BearerTokens``, T-SYNC-04). Real MSAL against a fake identity platform."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

from mailhub.domain.microsoft import GRAPH_SCOPES, SCOPES
from tests.unit.test_s4_ms_msal import AUTHORITY, CID, REDIRECT, FakeLogin, identity


class ScopedLogin(FakeLogin):
    """Answers with the scopes that were asked for (as Microsoft does)."""

    def _tokens(self, with_id: bool) -> dict[str, Any]:
        out = super()._tokens(with_id)
        asked = self.posts[-1].get("scope", "") if self.posts else ""
        out["scope"] = " ".join(s for s in str(asked).split() if s.startswith("https://"))
        return out


def graph_sign_in(login: FakeLogin) -> str:
    client = identity(login).client(CID, AUTHORITY)
    start = client.begin(REDIRECT, scopes=GRAPH_SCOPES)
    scopes = parse_qs(urlsplit(start.auth_url).query)["scope"][0].split()
    assert set(GRAPH_SCOPES) <= set(scopes) and "offline_access" in scopes
    assert not set(SCOPES) & set(scopes)  # one resource per sign-in
    login.nonce = parse_qs(urlsplit(start.auth_url).query)["nonce"][0]
    return client.finish(start.flow, {"code": "the-code", "state": start.state}).cache


def test_s5_graph_token_source_uses_graph_scopes_and_force_refresh() -> None:
    login = ScopedLogin()
    cache = graph_sign_in(login)
    saved: list[str] = []
    src = identity(login).token_source(
        CID, AUTHORITY, login.email, cache, saved.append, scopes=GRAPH_SCOPES
    )
    first = src.access_token()
    assert "Mail.ReadWrite" in login.posts[-1]["scope"]
    posts = len(login.posts)
    assert src.access_token() == first  # cached
    assert len(login.posts) == posts
    # The server refused the token early: a forced refresh skips the cached access token.
    second = src.access_token(force_refresh=True)
    assert second != first
    assert len(login.posts) == posts + 1
    assert login.posts[-1]["grant_type"] == "refresh_token"
    assert "Calendars.ReadWrite" in login.posts[-1]["scope"]
    assert saved and "AccessToken" not in json.loads(saved[-1])  # refresh token only at rest


def test_s5_imap_token_source_keeps_outlook_scopes() -> None:
    login = ScopedLogin()
    client = identity(login).client(CID, AUTHORITY)
    start = client.begin(REDIRECT)  # the default: IMAP/SMTP scopes
    assert "IMAP.AccessAsUser.All" in start.auth_url and "Mail.ReadWrite" not in start.auth_url
    login.nonce = parse_qs(urlsplit(start.auth_url).query)["nonce"][0]
    cache = client.finish(start.flow, {"code": "the-code", "state": start.state}).cache
    src = identity(login).token_source(CID, AUTHORITY, login.email, cache)
    src.access_token()
    assert "IMAP.AccessAsUser.All" in login.posts[-1]["scope"]
