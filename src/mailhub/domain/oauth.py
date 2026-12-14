"""Provider-neutral OAuth pieces shared by the Google (Gmail, Google Calendar) and Microsoft
Graph integrations. Pure code: no HTTP, no SDKs.

A ``BearerTokens`` object gives the access token that REST adapters put in the
``Authorization: Bearer`` header. It refreshes silently from the stored refresh token and
writes the updated token store back itself. ``force_refresh=True`` is used once after a 401,
when the provider says the token we sent expired early (T-SYNC-04).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

# Writes an updated serialized token store back to the SecretStore (under the account's ref).
Persist = Callable[[str], None]


class BearerTokens(Protocol):
    """Gives a valid OAuth access token. Blocking (callers run it in a worker thread).

    Raises ``AuthExpired`` when only a new interactive sign-in helps, and
    ``ProviderUnavailable`` when the token service cannot be reached.
    """

    def access_token(self, *, force_refresh: bool = False) -> str: ...
