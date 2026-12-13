"""Web accounts: a webmail site (Outlook on the web) shown inside mailhub's desktop window.

mailhub never sees the user's password or tokens for these: the site signs in inside its own
browser profile, like in any browser. This module holds the pure rules: URL presets and
validation, which hosts belong to the site's sign-in, and reading an unread count from a title.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from mailhub.domain.errors import ValidationError

MAX_URL = 2000


@dataclass(frozen=True)
class WebPreset:
    key: str
    label: str
    url: str  # empty for "custom"
    provider: str


WEB_PRESETS: dict[str, WebPreset] = {
    p.key: p
    for p in (
        WebPreset(
            "m365",
            "Microsoft 365 work or school (outlook.office.com)",
            "https://outlook.office.com/mail/",
            "outlook",
        ),
        WebPreset(
            "outlook_com",
            "Outlook.com personal (outlook.live.com)",
            "https://outlook.live.com/mail/",
            "outlook",
        ),
        WebPreset("custom", "Custom address (https)", "", "custom"),
    )
}

# Hosts of Outlook on the web. A custom URL on another host is accepted (any https site can be
# shown) but the form says it is not a known Outlook address.
OUTLOOK_HOSTS = frozenset(
    {
        "outlook.office.com",
        "outlook.office365.com",
        "outlook.live.com",
        "outlook.cloud.microsoft",
        "outlook.com",
    }
)

# Sites Microsoft sign-in and Outlook itself open in pop-up windows (sign-in, consent,
# attachment previews, OneDrive/SharePoint files). Pop-ups to these stay in mailhub's window
# with the account's own cookies; other new-window links go to the system browser.
MICROSOFT_SUFFIXES = (
    "microsoftonline.com",
    "microsoft.com",
    "microsoft365.com",
    "cloud.microsoft",
    "office.com",
    "office.net",
    "office365.com",
    "officeapps.live.com",
    "live.com",
    "live.net",
    "outlook.com",
    "sharepoint.com",
    "onedrive.com",
    "msauth.net",
    "msftauth.net",
    "msauthimages.net",
    "windows.net",
    "azure.com",
)

_TITLE_COUNT = re.compile(r"\((\d{1,6})\)")


def is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def validate_web_url(raw: str, *, allow_loopback_http: bool = False) -> str:
    """The normalized URL, or ValidationError. Only https (plain http only for a loopback test
    site, and only when ``allow_loopback_http`` is set: tests). No user name or password in
    the URL."""
    url = raw.strip()
    if not url:
        raise ValidationError("Enter the web address.")
    if len(url) > MAX_URL:
        raise ValidationError(f"The address can have at most {MAX_URL} characters.")
    if any(ch.isspace() or not ch.isprintable() for ch in url):
        raise ValidationError("The address cannot contain spaces.")
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("https", "http") or not host:
        raise ValidationError(
            "Enter a full https:// address, for example https://outlook.office.com/mail/."
        )
    if parts.username is not None or parts.password is not None:
        raise ValidationError("The address cannot contain a user name or password.")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValidationError("The address has an invalid port.") from exc
    if scheme == "http" and not (allow_loopback_http and is_loopback_host(host)):
        raise ValidationError("Only https:// addresses are allowed.")
    return urlunsplit((scheme, parts.netloc.lower(), parts.path or "/", parts.query, ""))


def is_outlook_url(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() in OUTLOOK_HOSTS


def host_matches(host: str, suffixes: tuple[str, ...] | frozenset[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == s or host.endswith("." + s) for s in suffixes)


def belongs_to_site(url: str, site_url: str) -> bool:
    """Whether a pop-up to ``url`` is part of the web account at ``site_url``: same host, or
    (for Outlook) Microsoft sign-in and Office hosts."""
    target = urlsplit(url)
    site = urlsplit(site_url)
    host = (target.hostname or "").lower()
    if not host:
        return False
    if host == (site.hostname or "").lower():
        return True
    return is_outlook_url(site_url) and host_matches(host, MICROSOFT_SUFFIXES)


def may_notify(origin_url: str, site_url: str) -> bool:
    """Whether a page at ``origin_url`` may show desktop notifications for the web account at
    ``site_url``: the site's own host, or (for Outlook) any Outlook on the web host, as Outlook
    moves between outlook.office.com, outlook.office365.com and outlook.cloud.microsoft."""
    host = (urlsplit(origin_url).hostname or "").lower()
    if not host or urlsplit(origin_url).scheme not in ("https", "http"):
        return False
    if host == (urlsplit(site_url).hostname or "").lower():
        return True
    return is_outlook_url(site_url) and host in OUTLOOK_HOSTS


def notification_origins(site_url: str) -> list[str]:
    """Origins granted notifications up front (so the site need not ask)."""
    p = urlsplit(site_url)
    own = f"{p.scheme}://{p.netloc}".lower()
    if not is_outlook_url(site_url):
        return [own]
    return sorted({own} | {f"https://{h}" for h in OUTLOOK_HOSTS})


def title_unread(title: str) -> int | None:
    """An unread count shown in a page title, such as "Inbox (3) - Outlook"; None if none."""
    m = _TITLE_COUNT.search(title)
    return int(m.group(1)) if m else None
