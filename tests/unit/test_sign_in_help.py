"""Clear sign-in errors and Gmail app-password handling (support fix after Sprint 3)."""

from __future__ import annotations

import imaplib
import smtplib

from mailhub.domain.errors import AuthExpired
from mailhub.providers.imap_smtp.adapter import _server_says
from mailhub.providers.imap_smtp.config import ImapSmtpConfig, normalize_password, sign_in_hint


def cfg(imap: str, smtp: str) -> ImapSmtpConfig:
    return ImapSmtpConfig(
        email="me@example.com",
        username="me@example.com",
        imap_host=imap,
        imap_port=993,
        imap_security="ssl",
        smtp_host=smtp,
        smtp_port=465,
        smtp_security="ssl",
    )


GMAIL = cfg("imap.gmail.com", "smtp.gmail.com")
OTHER = cfg("mail.example.org", "mail.example.org")
MS = cfg("outlook.office365.com", "smtp.office365.com")


def test_gmail_app_password_spaces_and_newline_removed() -> None:
    assert normalize_password(GMAIL, "abcd efgh ijkl mnop\n") == "abcdefghijklmnop"
    assert normalize_password(cfg("IMAP.GMAIL.COM", "x"), " ab cd ") == "abcd"


def test_other_passwords_kept_exactly() -> None:
    assert normalize_password(OTHER, " pass word ") == " pass word "


def test_hints_are_provider_specific() -> None:
    assert "app password" in sign_in_hint(GMAIL)
    assert "myaccount.google.com/apppasswords" in sign_in_hint(GMAIL)
    assert "OAuth" in sign_in_hint(MS)
    assert sign_in_hint(OTHER) == "Check the user name and password."


def test_server_reason_is_shown_cleanly() -> None:
    err = imaplib.IMAP4.error("b'[AUTHENTICATIONFAILED] Invalid credentials (Failure)'")
    wrapped = AuthExpired(f"login rejected: {err}")
    wrapped.__cause__ = err
    assert (
        _server_says(wrapped)
        == " (server said: [AUTHENTICATIONFAILED] Invalid credentials (Failure))"
    )
    plain = AuthExpired("login rejected: bad credentials")
    assert _server_says(plain) == " (server said: bad credentials)"
    smtp = smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted.")
    assert _server_says(smtp) == " (server said: 5.7.8 Username and Password not accepted.)"
    assert _server_says(AuthExpired("")) == ""
