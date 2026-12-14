"""Gmail and Google Calendar through Google sign-in (OAuth 2.0 for installed apps, loopback
redirect): constants, settings validation, the shared result types of the OAuth client, and the
plain-language explanations of Google's sign-in errors.

Pure code: no HTTP. The OAuth client lives in ``providers/google/oauth.py``.

Registration: the user creates a "Desktop app" OAuth client in Google Cloud and pastes its
Client ID and Client secret into MailHub. The Client ID is a setting; the secret goes into the
SecretStore (``CLIENT_SECRET_REF``). Google says desktop-app secrets are not confidential, but
MailHub still never logs it or stores it in the database.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from mailhub.domain.errors import ValidationError

APP_NAME = "mailhub"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105  (an endpoint, not a secret)
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me/"

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar"
# One sign-in serves mail and calendar.
SCOPES = ("openid", "email", "profile", GMAIL_SCOPE, CALENDAR_SCOPE)

CALLBACK_PATH = "/auth/google/callback"
CLIENT_ID_KEY = "google.client_id"
CLIENT_SECRET_REF = "google.client_secret"  # noqa: S105  (the SecretStore key, not a secret)
ENV_CLIENT_ID = "MAILHUB_GOOGLE_CLIENT_ID"
ENV_CLIENT_SECRET = "MAILHUB_GOOGLE_CLIENT_SECRET"  # noqa: S105

_CLIENT_ID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{4,200}\.apps\.googleusercontent\.com$")


def redirect_uri(port: int) -> str:
    """Desktop-app clients accept any loopback port and path, so nothing is registered."""
    return f"http://127.0.0.1:{port}{CALLBACK_PATH}"


def validate_client_id(value: str) -> str:
    v = value.strip()
    if not _CLIENT_ID_RE.match(v):
        raise ValidationError(
            "The Client ID ends with .apps.googleusercontent.com. Copy it from Google Cloud "
            "console → Google Auth Platform → Clients (a client of type Desktop app)."
        )
    return v


def validate_client_secret(value: str) -> str:
    v = value.strip()
    if not v or len(v) > 200 or any(c.isspace() for c in v):
        raise ValidationError(
            "Paste the Client secret of the same Desktop app client (shown when the client is "
            "created, or under Clients → your client → Client secrets)."
        )
    return v


def id_token_claims(id_token: str) -> dict[str, Any]:
    """The claims of an ID token received directly from Google's token endpoint over TLS
    (OpenID Connect allows skipping the signature check in that case). {} if unreadable."""
    parts = id_token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, UnicodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def has_gmail_scope(granted: str | tuple[str, ...] | list[str]) -> bool:
    scopes = granted.split() if isinstance(granted, str) else list(granted)
    return GMAIL_SCOPE in scopes or "https://mail.google.com/" in scopes


# -- results of the OAuth client (implemented in providers/google) --------------------------


@dataclass(frozen=True)
class GoogleAuthStart:
    auth_url: str
    state: str
    verifier: str = field(repr=False)  # PKCE code verifier


@dataclass(frozen=True)
class GoogleSignedIn:
    email: str
    name: str
    scopes: tuple[str, ...]
    store: str = field(repr=False)  # serialized token store: a secret


class GoogleOAuthError(Exception):
    """Google answered with an OAuth error (``error`` + ``error_description``)."""

    def __init__(self, error: str, description: str = "") -> None:
        super().__init__(error)
        self.error = error
        self.description = description


# -- explanations ----------------------------------------------------------------------------

ProblemKind = Literal[
    "cancelled",
    "wrong_client",
    "expired",
    "redirect_mismatch",
    "org_internal",
    "admin_policy",
    "not_test_user",
    "missing_scope",
    "api_disabled",
    "not_configured",
    "network",
    "wrong_account",
    "unknown",
]


@dataclass(frozen=True)
class GoogleProblem:
    kind: ProblemKind
    title: str
    message: str
    code: str | None = None  # Google's error code, shown for support
    detail: str | None = None  # Google's own wording, shortened; shown escaped


class GoogleSignInError(ValidationError):
    def __init__(self, problem: GoogleProblem) -> None:
        super().__init__(f"{problem.title} {problem.message}")
        self.problem = problem


def _short(text: str, limit: int = 300) -> str | None:
    t = " ".join(text.split())
    if not t:
        return None
    return t if len(t) <= limit else t[: limit - 1] + "…"


def explain_google_error(error: str, description: str = "") -> GoogleProblem:
    """Turn Google's ``error`` / ``error_description`` into guidance for the user."""
    err = (error or "").strip().lower()
    low = (description or "").lower()
    code = err or None
    detail = _short(description or "")

    def problem(kind: ProblemKind, title: str, message: str) -> GoogleProblem:
        return GoogleProblem(kind, title, message, code, detail)

    if err == "org_internal" or "org_internal" in low:
        return problem(
            "org_internal",
            "This Google Cloud app is limited to one organization.",
            "Its Audience is set to Internal, so only accounts of that Google Workspace "
            "organization can sign in. In Google Cloud console → Google Auth Platform → "
            "Audience, make it External (and add yourself as a test user), or sign in with an "
            "account of that organization.",
        )
    if err == "admin_policy_enforced" or "admin_policy_enforced" in low:
        return problem(
            "admin_policy",
            "Your organization's Google administrator blocked this app.",
            "Your Google Workspace administrator does not allow this app to access your "
            "account. Ask them to trust the app's Client ID (Admin console → Security → API "
            "controls), then sign in again.",
        )
    if (
        "not completed the google verification" in low
        or "test user" in low
        or "testers" in low
        or ("access_denied" in err and "verif" in low)
    ):
        return problem(
            "not_test_user",
            "Google blocked the sign-in: the app is in testing and you are not a test user.",
            "In Google Cloud console → Google Auth Platform → Audience, add this Google "
            "account under Test users, then sign in again. (Sign-ins of test users expire "
            "after 7 days while the app is in testing; then just sign in again.)",
        )
    if err == "access_denied":
        return problem(
            "cancelled",
            "Sign-in was cancelled.",
            "Nothing was added. Click Sign in with Google to try again, and allow MailHub to "
            "read, send and organize your mail and use your calendar.",
        )
    if err in ("invalid_client", "unauthorized_client", "deleted_client"):
        return problem(
            "wrong_client",
            "Google does not accept this Client ID and secret.",
            "Check both in the Gmail (Google sign-in) section: copy them again from Google "
            "Cloud console → Google Auth Platform → Clients. The client must be of type "
            "Desktop app, and the secret must belong to the same client.",
        )
    if err == "redirect_uri_mismatch":
        return problem(
            "redirect_mismatch",
            "Google refused the return address.",
            "The client is probably of type Web application. Create a client of type "
            "Desktop app instead (it accepts MailHub's local return address on any port) and "
            "enter its Client ID and secret.",
        )
    if err == "invalid_grant":
        return problem(
            "expired",
            "Your Google sign-in has expired.",
            "Sign in with Google again to keep syncing. Nothing on this computer was lost. "
            "(While the Google Cloud app is in testing, Google ends sign-ins after 7 days.)",
        )
    if err in ("access_not_configured", "service_disabled") or "has not been used" in low:
        return problem(
            "api_disabled",
            "The Gmail API is not enabled for this Google Cloud project.",
            "In Google Cloud console → APIs & Services → Library, enable the Gmail API and "
            "the Google Calendar API, wait a minute, then try again.",
        )
    return problem(
        "unknown",
        "Google sign-in failed.",
        "Try again. If it keeps failing, check the Client ID and secret and the setup steps "
        "in the Gmail (Google sign-in) section of the Accounts page.",
    )


NOT_CONFIGURED = GoogleProblem(
    "not_configured",
    "Google sign-in is not set up yet.",
    "Enter the Client ID and Client secret of your Google Cloud Desktop app client first.",
)

MISSING_SCOPE = GoogleProblem(
    "missing_scope",
    "Google did not give MailHub access to your mail.",
    "On Google's consent screen the box for reading, composing, sending and organizing your "
    "email was not ticked. Sign in with Google again and tick every box MailHub asks for.",
)


def network_problem(detail: str = "") -> GoogleProblem:
    return GoogleProblem(
        "network",
        "Cannot reach Google.",
        "Check your internet connection and try again.",
        detail=_short(detail),
    )


def wrong_account_problem(expected: str, got: str) -> GoogleProblem:
    return GoogleProblem(
        "wrong_account",
        "You signed in with a different Google account.",
        f"This account is {expected}, but Google signed you in as {got}. Sign in again and "
        "pick the right account (or add the other one as a new account). Nothing was changed.",
    )


def problem_from_params(params: Mapping[str, str]) -> GoogleProblem:
    return explain_google_error(params.get("error", ""), params.get("error_description", ""))
