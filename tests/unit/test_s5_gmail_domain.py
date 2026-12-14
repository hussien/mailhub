"""Gmail adapter and Google sign-in building blocks: label mapping, flags, search queries,
header rebuild, Bcc for the Gmail API, Google error guidance, PKCE and the token source."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from mailhub.clock import FakeClock
from mailhub.domain.errors import AuthExpired, ProviderUnavailable, ValidationError
from mailhub.domain.google import (
    GMAIL_SCOPE,
    explain_google_error,
    has_gmail_scope,
    id_token_claims,
    redirect_uri,
    validate_client_id,
    validate_client_secret,
)
from mailhub.domain.mime import parse_message
from mailhub.domain.search_query import ServerQuery
from mailhub.providers.google.gmail import (
    ARCHIVE,
    flags_of,
    folder_for_label,
    gmail_query,
    in_folder,
    rebuild_headers,
    with_bcc,
)
from mailhub.providers.google.oauth import GoogleOAuth, GoogleTokens, pkce_pair

T0 = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)


def test_label_mapping() -> None:
    def f(lid: str, type_: str = "system", name: str = "") -> tuple[str, str, str | None] | None:
        r = folder_for_label({"id": lid, "name": name or lid, "type": type_})
        return None if r is None else (r.remote_id, r.name, r.role)

    assert f("INBOX") == ("INBOX", "Inbox", "inbox")
    assert f("SENT") == ("SENT", "Sent", "sent")
    assert f("DRAFT") == ("DRAFT", "Drafts", "drafts")
    assert f("TRASH") == ("TRASH", "Trash", "trash")
    assert f("SPAM") == ("SPAM", "Spam", "junk")
    for skipped in ("UNREAD", "STARRED", "IMPORTANT", "CHAT", "CATEGORY_SOCIAL"):
        assert f(skipped) is None
    assert f("Label_7", "user", "Work/Grants") == ("Label_7", "Work/Grants", None)


def test_flags_and_folder_membership() -> None:
    assert flags_of(["INBOX", "UNREAD"]) == frozenset()
    assert flags_of(["INBOX", "STARRED"]) == {"\\Seen", "\\Flagged"}
    assert in_folder("INBOX", ["INBOX"])
    assert not in_folder("INBOX", ["INBOX", "TRASH"])  # trashed mail leaves every label
    assert in_folder("TRASH", ["INBOX", "TRASH"])
    assert in_folder(ARCHIVE, ["Label_1", "UNREAD"])
    assert not in_folder(ARCHIVE, ["SENT"])
    assert not in_folder(ARCHIVE, ["INBOX"])


def test_gmail_query_building() -> None:
    q = ServerQuery(
        text=("orchid", 'say "hi"  there'),
        subject=("grant report",),
        from_=("ada@x.test",),
        to=("bob",),
        since=date(2025, 1, 5),
        before=date(2025, 2, 1),
        unread=True,
        flagged=True,
    )
    assert gmail_query(q) == (
        '"orchid" "say hi there" subject:"grant report" from:"ada@x.test" to:"bob" '
        "after:2025/01/05 before:2025/02/01 is:unread is:starred"
    )
    assert gmail_query(ServerQuery(text=('"',))) == ""


def test_header_rebuild_keeps_multipart_and_unfolds() -> None:
    raw = rebuild_headers(
        [
            {"name": "Subject", "value": "a long\r\n subject"},
            {"name": "From", "value": "Ada <ada@x.test>"},
            {"name": "Message-ID", "value": "<m1@x.test>"},
            {"name": "Content-Type", "value": 'multipart/mixed; boundary="b"'},
            {"name": "Bad: name", "value": "dropped"},
            {"name": "X-Evil", "value": "one\r\nInjected: yes"},
        ]
    )
    assert raw.endswith(b"\r\n\r\n")
    assert b"multipart/mixed" in raw
    assert b"\r\nInjected" not in raw
    parsed = parse_message(raw, headers_only=True)
    assert parsed.subject == "a long subject"
    assert parsed.message_id == "<m1@x.test>"


def test_bcc_added_for_hidden_recipients() -> None:
    raw = b"From: me@x.test\r\nTo: A <a@x.test>\r\nCc: c@x.test\r\n\r\nbody"
    out = with_bcc(raw, ("a@x.test", "C@x.test", "h@x.test"))
    assert out.startswith(b"Bcc: h@x.test\r\n") and out.endswith(b"\r\n\r\nbody")
    assert with_bcc(raw, ("a@x.test",)) == raw


@pytest.mark.parametrize(
    ("error", "desc", "kind"),
    [
        ("access_denied", "", "cancelled"),
        ("access_denied", "app has not completed the Google verification process", "not_test_user"),
        ("invalid_client", "", "wrong_client"),
        ("invalid_grant", "Token has been expired or revoked.", "expired"),
        ("redirect_uri_mismatch", "", "redirect_mismatch"),
        ("org_internal", "", "org_internal"),
        ("admin_policy_enforced", "", "admin_policy"),
        ("weird", "", "unknown"),
    ],
)
def test_google_error_explanations(error: str, desc: str, kind: str) -> None:
    p = explain_google_error(error, desc)
    assert p.kind == kind and p.title and p.message
    assert p.code == error


def test_client_id_and_secret_validation() -> None:
    cid = "123456-abc.apps.googleusercontent.com"
    assert validate_client_id(f"  {cid} ") == cid
    for bad in ("", "abc", "x.apps.googleusercontent.com.evil", "a b.apps.googleusercontent.com"):
        with pytest.raises(ValidationError):
            validate_client_id(bad)
    assert validate_client_secret(" GOCSPX-x ") == "GOCSPX-x"
    with pytest.raises(ValidationError):
        validate_client_secret("has space")
    assert redirect_uri(8765) == "http://127.0.0.1:8765/auth/google/callback"
    assert has_gmail_scope(f"openid {GMAIL_SCOPE}") and not has_gmail_scope("openid email")


def test_pkce_and_auth_url() -> None:
    verifier, challenge = pkce_pair()
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert challenge == digest.decode() and 43 <= len(verifier) <= 128
    start = GoogleOAuth().begin(
        "c.apps.googleusercontent.com", "http://127.0.0.1:1/cb", login_hint="a@x"
    )
    assert "login_hint=a%40x" in start.auth_url and f"state={start.state}" in start.auth_url
    assert "access_type=offline" in start.auth_url and "prompt=consent" in start.auth_url
    assert start.verifier not in start.auth_url


def test_id_token_claims() -> None:
    payload = base64.urlsafe_b64encode(json.dumps({"email": "a@x.test"}).encode()).rstrip(b"=")
    assert id_token_claims(f"h.{payload.decode()}.s") == {"email": "a@x.test"}
    assert id_token_claims("garbage") == {}


class _TokenEndpoint:
    def __init__(self, status: int = 200, body: dict[str, object] | None = None) -> None:
        self.status = status
        self.body = body or {"access_token": "new-at", "expires_in": 3600, "scope": GMAIL_SCOPE}
        self.forms: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.forms.append(request.content.decode())
        return httpx.Response(self.status, json=self.body)


def _store(expiry: datetime) -> str:
    return json.dumps(
        {
            "refresh_token": "rt",
            "access_token": "old-at",
            "expiry": expiry.isoformat(),
            "email": "a@x",
        }
    )


def test_tokens_refresh_near_expiry_and_persist() -> None:
    clock = FakeClock(T0)
    ep = _TokenEndpoint()
    saved: list[str] = []
    t = GoogleTokens(
        "cid",
        "secret",
        _store(T0 + timedelta(minutes=30)),
        saved.append,
        transport=httpx.MockTransport(ep),
        clock=clock,
    )
    assert t.access_token() == "old-at" and ep.forms == []
    clock.advance(timedelta(minutes=29, seconds=30))  # within a minute of expiry
    assert t.access_token() == "new-at"
    assert "client_secret=secret" in ep.forms[0] and "refresh_token=rt" in ep.forms[0]
    assert json.loads(saved[-1])["access_token"] == "new-at"
    assert json.loads(saved[-1])["refresh_token"] == "rt"
    # force_refresh right after a refresh reuses it (several 401s at once refresh once).
    assert t.access_token(force_refresh=True) == "new-at" and len(ep.forms) == 1


def test_tokens_refresh_errors() -> None:
    clock = FakeClock(T0)
    expired = _store(T0 - timedelta(minutes=1))
    bad = _TokenEndpoint(400, {"error": "invalid_grant", "error_description": "revoked"})
    t = GoogleTokens("cid", "s", expired, transport=httpx.MockTransport(bad), clock=clock)
    with pytest.raises(AuthExpired, match="expired"):
        t.access_token()
    down = _TokenEndpoint(503, {})
    t = GoogleTokens("cid", "s", expired, transport=httpx.MockTransport(down), clock=clock)
    with pytest.raises(ProviderUnavailable):
        t.access_token()

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no network")

    t = GoogleTokens("cid", "s", expired, transport=httpx.MockTransport(boom), clock=clock)
    with pytest.raises(ProviderUnavailable):
        t.access_token()
    t = GoogleTokens("cid", "", expired, clock=clock)
    with pytest.raises(AuthExpired):
        t.access_token()
