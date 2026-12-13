from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

Security = Literal["ssl", "starttls", "none"]
AuthKind = Literal["password", "xoauth2"]


@dataclass(frozen=True)
class ImapSmtpConfig:
    email: str
    username: str
    imap_host: str
    imap_port: int = 993
    imap_security: Security = "ssl"
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: Security = "ssl"
    append_sent: bool = True  # most IMAP servers do not save sent mail themselves
    timeout: float = 30.0
    # "password": LOGIN with the stored password. "xoauth2": Microsoft OAuth; the stored secret
    # is the token cache, and the token is bound to this client ID and authority.
    auth: AuthKind = "password"
    oauth_client_id: str = ""
    oauth_authority: str = ""

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ImapSmtpConfig:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


GOOGLE_HOSTS = ("imap.gmail.com", "smtp.gmail.com", "imap.googlemail.com", "smtp.googlemail.com")
MICROSOFT_HOSTS = ("outlook.office365.com", "smtp.office365.com", "imap-mail.outlook.com")


def is_google(config: ImapSmtpConfig) -> bool:
    return config.imap_host.lower() in GOOGLE_HOSTS or config.smtp_host.lower() in GOOGLE_HOSTS


def is_microsoft(config: ImapSmtpConfig) -> bool:
    return (
        config.imap_host.lower() in MICROSOFT_HOSTS or config.smtp_host.lower() in MICROSOFT_HOSTS
    )


def normalize_password(config: ImapSmtpConfig, password: str) -> str:
    """Google shows app passwords as four groups of four letters ("abcd efgh ijkl mnop"),
    and a pasted copy often keeps those spaces or a trailing newline. App passwords never
    contain spaces, so they are removed for Google servers. Other passwords are kept as typed."""
    if is_google(config):
        return "".join(password.split())
    return password


def sign_in_hint(config: ImapSmtpConfig) -> str:
    """Provider-specific advice shown after a rejected sign-in."""
    if is_google(config):
        return (
            "Gmail needs a 16-letter app password, not your normal Google password: turn on "
            "2-Step Verification, then create one at https://myaccount.google.com/apppasswords. "
            "Also check that the email address is your full Gmail address."
        )
    if is_microsoft(config):
        return (
            "Outlook.com and most Microsoft 365 accounts no longer accept passwords from other "
            "mail apps; they need Microsoft sign-in (OAuth): use Sign in with Microsoft in the "
            "Microsoft 365 section of the Accounts page instead."
        )
    return "Check the user name and password."
