"""Microsoft 365 / Outlook.com sign-in (OAuth 2.0 for Microsoft Graph, or for IMAP and SMTP):
constants, settings validation, and the plain-language explanations of Microsoft's sign-in
errors.

Pure code: no MSAL, no network. The MSAL wrapper lives in ``providers/microsoft``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from mailhub.domain.errors import ValidationError

APP_NAME = "mailhub"
# Delegated permissions. MSAL adds openid, profile and offline_access itself (and refuses
# them when passed), so only the two Exchange scopes are requested explicitly.
SCOPES = (
    "https://outlook.office.com/IMAP.AccessAsUser.All",
    "https://outlook.office.com/SMTP.Send",
)
PERMISSIONS = ("IMAP.AccessAsUser.All", "SMTP.Send", "offline_access")
# Microsoft Graph (Sprint 5, the recommended connection): mail, sending, the calendar and the
# signed-in user's profile. Again MSAL adds openid, profile and offline_access itself.
GRAPH_RESOURCE = "https://graph.microsoft.com"
GRAPH_SCOPES = tuple(
    f"{GRAPH_RESOURCE}/{p}"
    for p in ("Mail.ReadWrite", "Mail.Send", "Calendars.ReadWrite", "User.Read")
)
GRAPH_PERMISSIONS = (
    "Mail.ReadWrite",
    "Mail.Send",
    "Calendars.ReadWrite",
    "User.Read",
    "offline_access",
)

# How a Microsoft account is connected: through Microsoft Graph (an AccountKind.GRAPH account)
# or over IMAP/SMTP with XOAUTH2 (an AccountKind.IMAP account with auth="xoauth2").
CONNECTION_GRAPH = "graph"
CONNECTION_IMAP = "imap"
CONNECTIONS = (CONNECTION_GRAPH, CONNECTION_IMAP)


def scopes_for(connection: str) -> tuple[str, ...]:
    return GRAPH_SCOPES if connection == CONNECTION_GRAPH else SCOPES


def permissions_for(connection: str) -> tuple[str, ...]:
    return GRAPH_PERMISSIONS if connection == CONNECTION_GRAPH else PERMISSIONS


def normalize_connection(value: str | None) -> str:
    """The connection a new sign-in uses: Graph unless IMAP/SMTP was picked."""
    v = (value or "").strip().lower()
    return CONNECTION_IMAP if v == CONNECTION_IMAP else CONNECTION_GRAPH


AUTHORITY_HOST = "https://login.microsoftonline.com"
DEFAULT_AUTHORITY = f"{AUTHORITY_HOST}/common"
CALLBACK_PATH = "/auth/microsoft/callback"
# What the user registers in Entra. Microsoft ignores the port of a loopback redirect URI,
# so the URI the app sends (with its port) matches this one.
REGISTERED_REDIRECT_URI = f"http://localhost{CALLBACK_PATH}"
CLIENT_ID_KEY = "microsoft.client_id"
AUTHORITY_KEY = "microsoft.authority"
ENV_CLIENT_ID = "MAILHUB_MS_CLIENT_ID"

_GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_AADSTS_RE = re.compile(r"AADSTS(\d+)")


def redirect_uri(port: int) -> str:
    return f"http://localhost:{port}{CALLBACK_PATH}"


def validate_client_id(value: str) -> str:
    """The Application (client) ID: a GUID such as 1b2c3d4e-.... Returned lower-cased."""
    v = value.strip().strip("{}").lower()
    if not _GUID_RE.match(v):
        raise ValidationError(
            "The Application (client) ID is a GUID like 0a1b2c3d-1234-5678-9abc-0123456789ab. "
            "Copy it from the app's Overview page in Microsoft Entra."
        )
    return v


def normalize_authority(value: str) -> str:
    """Accept common, organizations, consumers, a tenant ID or domain, or the full
    https://login.microsoftonline.com/... URL. Empty means common."""
    v = value.strip().rstrip("/")
    if not v:
        return DEFAULT_AUTHORITY
    lowered = v.lower()
    if lowered.startswith(AUTHORITY_HOST + "/"):
        tenant = lowered[len(AUTHORITY_HOST) + 1 :]
    elif "://" in lowered or "/" in lowered:
        raise ValidationError(f"The sign-in authority must start with {AUTHORITY_HOST}/.")
    else:
        tenant = lowered
    if not (
        tenant in ("common", "organizations", "consumers")
        or _GUID_RE.match(tenant)
        or _DOMAIN_RE.match(tenant)
    ):
        raise ValidationError(
            "The sign-in authority must be common, organizations, consumers, a tenant ID "
            "or a tenant domain such as contoso.onmicrosoft.com."
        )
    return f"{AUTHORITY_HOST}/{tenant}"


def email_from_claims(claims: Mapping[str, Any]) -> tuple[str, str]:
    """(email, user name for XOAUTH2) from ID-token claims. The ``email`` claim is the mail
    address when Microsoft sends it; ``preferred_username`` (the sign-in name, usually the same
    address) is what the token belongs to, so it is the XOAUTH2 user."""
    login = str(claims.get("preferred_username") or claims.get("upn") or "").strip()
    email = str(claims.get("email") or "").strip() or login
    if "@" not in email:
        raise ValidationError(
            "Microsoft did not say which email address you signed in with. Try again, and pick "
            "a work, school or Outlook.com account."
        )
    return email, login or email


@dataclass(frozen=True)
class MicrosoftServers:
    """Where Microsoft mailboxes are reached. Tests point this at a local server."""

    imap_host: str = "outlook.office365.com"
    imap_port: int = 993
    imap_security: Literal["ssl", "starttls", "none"] = "ssl"
    smtp_host: str = "smtp.office365.com"
    smtp_port: int = 587
    smtp_security: Literal["ssl", "starttls", "none"] = "starttls"


OFFICE365 = MicrosoftServers()


# -- results of the OAuth client (implemented in providers/microsoft) -----------------------


@dataclass(frozen=True)
class AuthStart:
    auth_url: str
    state: str
    flow: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class SignedIn:
    email: str
    login: str
    name: str
    cache: str = field(repr=False)  # serialized token cache: a secret


class OAuthFailure(Exception):
    """Microsoft answered with an OAuth error (``error`` + ``error_description``)."""

    def __init__(self, error: str, description: str = "") -> None:
        super().__init__(error)
        self.error = error
        self.description = description


# -- explanations ----------------------------------------------------------------------------

ProblemKind = Literal[
    "admin_consent",
    "wrong_client_id",
    "redirect_mismatch",
    "not_public_client",
    "user_not_assigned",
    "wrong_account_type",
    "blocked_by_policy",
    "cancelled",
    "expired",
    "smtp_disabled",
    "imap_refused",
    "not_configured",
    "network",
    "wrong_account",
    "unknown",
]


@dataclass(frozen=True)
class SignInProblem:
    kind: ProblemKind
    title: str
    message: str
    # Text the user can send to their IT department, when IT has to act.
    it_request: str | None = None
    # The Microsoft error code (e.g. AADSTS65001), shown for support.
    code: str | None = None
    # Microsoft's own wording, shortened. Shown escaped, as plain text.
    detail: str | None = None


class MicrosoftSignInError(ValidationError):
    def __init__(self, problem: SignInProblem) -> None:
        super().__init__(f"{problem.title} {problem.message}")
        self.problem = problem


def it_request_text(
    client_id: str, app_name: str = APP_NAME, connection: str = CONNECTION_IMAP
) -> str:
    perms = ", ".join(permissions_for(connection))
    if connection == CONNECTION_GRAPH:
        return (
            f'Please approve the mail app "{app_name}" for our Microsoft 365 tenant '
            f"(admin consent). Application (client) ID: {client_id}. It is a desktop app that "
            f"reads and sends my own mail and reads and updates my own calendar through "
            f"Microsoft Graph. Delegated permissions it asks for: {perms}."
        )
    return (
        f'Please approve the mail app "{app_name}" for our Microsoft 365 tenant '
        f"(admin consent). Application (client) ID: {client_id}. It is a desktop app that "
        f"reads and sends my own mail over IMAP and SMTP with OAuth. Delegated permissions "
        f"it asks for: {perms}. IMAP and SMTP AUTH must also be allowed for my mailbox."
    )


def _codes(text: str) -> set[int]:
    return {int(c) for c in _AADSTS_RE.findall(text)}


def _short(text: str, limit: int = 300) -> str | None:
    t = " ".join(text.split())
    if not t:
        return None
    return t if len(t) <= limit else t[: limit - 1] + "…"


def explain_sign_in_error(
    error: str,
    description: str = "",
    *,
    client_id: str = "",
    app_name: str = APP_NAME,
    connection: str = CONNECTION_IMAP,
) -> SignInProblem:
    """Turn Microsoft's ``error`` / ``error_description`` into guidance for the user."""
    err = (error or "").strip().lower()
    desc = description or ""
    low = desc.lower()
    codes = _codes(desc)
    code = f"AADSTS{min(codes)}" if codes else (err or None)
    detail = _short(desc)

    def problem(
        kind: ProblemKind, title: str, message: str, it: str | None = None
    ) -> SignInProblem:
        return SignInProblem(kind, title, message, it, code, detail)

    if codes & {65004} or (err == "access_denied" and ("declined" in low or "cancel" in low)):
        return problem(
            "cancelled",
            "Sign-in was cancelled.",
            "Nothing was added. Click Sign in with Microsoft to try again, and accept the "
            "permissions mailhub asks for (reading and sending your mail).",
        )
    if codes & {65001, 90094, 90095, 900941} or (
        "admin" in low and ("approval" in low or "consent" in low or "approve" in low)
    ):
        return problem(
            "admin_consent",
            "Your organization's approval is needed.",
            "Your Microsoft 365 organization lets only apps approved by its administrators "
            "read mail. Send the request below to your IT help desk. After they approve "
            f"{app_name}, sign in again.",
            it_request_text(client_id or "(your client ID)", app_name, connection),
        )
    if codes & {700016}:
        return problem(
            "wrong_client_id",
            "Microsoft does not know this Application (client) ID.",
            "Check the client ID in the Microsoft 365 section below: copy it again from the "
            "app's Overview page in Microsoft Entra. If the app was registered for 'Accounts "
            "in this organizational directory only', sign-in from other organizations fails: "
            "choose 'Accounts in any organizational directory and personal Microsoft accounts' "
            "under Authentication, or set the sign-in authority to that tenant.",
        )
    if codes & {50011, 500113}:
        return problem(
            "redirect_mismatch",
            "The redirect URI is not registered.",
            "In Microsoft Entra, open the app, then Authentication > Add a platform > Mobile "
            "and desktop applications, and add exactly this custom redirect URI: "
            f"{REGISTERED_REDIRECT_URI}",
        )
    if codes & {7000218, 700025, 70002}:
        return problem(
            "not_public_client",
            "The app is registered as a web app, not a desktop app.",
            "In Microsoft Entra, open the app's Authentication page: add the redirect URI "
            f"{REGISTERED_REDIRECT_URI} under 'Mobile and desktop applications' (not 'Web'), "
            "and set 'Allow public client flows' to Yes. mailhub uses no client secret.",
        )
    if codes & {50105}:
        return problem(
            "user_not_assigned",
            "Your account is not allowed to use this app.",
            "Your organization limits who may use this app. Ask your IT help desk to assign "
            "you to it.",
            it_request_text(client_id or "(your client ID)", app_name, connection),
        )
    if codes & {50020, 50194, 9002331, 50128, 90072}:
        return problem(
            "wrong_account_type",
            "This account type cannot sign in to this app.",
            "The app registration does not accept this kind of account. In Microsoft Entra, "
            "set Supported account types to 'Accounts in any organizational directory and "
            "personal Microsoft accounts', or set the sign-in authority (advanced settings "
            "below) to your organization's tenant.",
        )
    if codes & {53003, 53000, 53001, 530003}:
        return problem(
            "blocked_by_policy",
            "Your organization's sign-in policy blocked this app.",
            "A Conditional Access policy of your organization does not allow this sign-in "
            "(for example, it requires a managed device). Ask your IT help desk.",
            it_request_text(client_id or "(your client ID)", app_name, connection),
        )
    if err in ("invalid_grant", "interaction_required", "login_required") or codes & {
        50173,
        70000,
        70008,
        700082,
        50076,
        50079,
        50078,
        50132,
        50133,
        700084,
    }:
        return problem(
            "expired",
            "Your Microsoft sign-in has expired.",
            "Sign in with Microsoft again to keep syncing. Nothing on this computer was lost.",
        )
    if err == "consent_required":
        return problem(
            "admin_consent",
            "Your organization's approval is needed.",
            "Microsoft asks for consent that only an administrator can give. Send the "
            "request below to your IT help desk.",
            it_request_text(client_id or "(your client ID)", app_name, connection),
        )
    if err == "access_denied":
        return problem(
            "cancelled",
            "Sign-in was not completed.",
            "Microsoft did not grant access. Try again, and accept the permissions mailhub "
            "asks for. If your organization shows an approval page, ask your IT help desk.",
        )
    return problem(
        "unknown",
        "Microsoft sign-in failed.",
        "Try again. If it keeps failing, check the client ID and the app registration "
        "steps in the Microsoft 365 section of the Accounts page.",
    )


SMTP_DISABLED = SignInProblem(
    "smtp_disabled",
    "Sending is turned off for this mailbox.",
    "Your organization has turned off SMTP sign-in (SMTP AUTH), so mailhub can read your mail "
    "but cannot send from this account. Ask your IT help desk to enable 'Authenticated SMTP' "
    "for your mailbox, or sign in again and choose Microsoft Graph, which sends without SMTP.",
    code="5.7.139",
)

IMAP_REFUSED = SignInProblem(
    "imap_refused",
    "Microsoft accepted the sign-in, but the mail server refused it.",
    "IMAP may be turned off for your mailbox. Ask your IT help desk to enable IMAP for your "
    "mailbox, then sign in again.",
)


def explain_smtp_error(code: int, text: str | bytes) -> SignInProblem | None:
    """SMTP replies with a known Microsoft meaning; None for anything else."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    low = text.lower()
    if code == 535 and (
        "smtpclientauthentication is disabled" in low
        or ("5.7.139" in low and "security defaults" in low)
    ):
        return SMTP_DISABLED
    return None


NOT_CONFIGURED = SignInProblem(
    "not_configured",
    "Microsoft sign-in is not set up yet.",
    "Enter your app's Application (client) ID in the Microsoft 365 section first.",
)


def network_problem(detail: str = "") -> SignInProblem:
    return SignInProblem(
        "network",
        "Cannot reach Microsoft.",
        "Check your internet connection and try again.",
        detail=_short(detail),
    )


def wrong_account_problem(expected: str, got: str) -> SignInProblem:
    return SignInProblem(
        "wrong_account",
        "You signed in with a different account.",
        f"This account is {expected}, but Microsoft signed you in as {got}. Sign in again and "
        "pick the right account (or add the other one as a new account).",
    )
