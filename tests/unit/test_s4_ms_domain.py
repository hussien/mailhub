"""Microsoft sign-in, pure parts (T-ACC-01): XOAUTH2 SASL bytes, client ID and authority
validation, ID-token claims, and the plain-language mapping of Microsoft's sign-in errors."""

from __future__ import annotations

import base64
import smtplib

import pytest

from mailhub.domain.errors import Rejected, ValidationError
from mailhub.domain.microsoft import (
    DEFAULT_AUTHORITY,
    REGISTERED_REDIRECT_URI,
    email_from_claims,
    explain_sign_in_error,
    explain_smtp_error,
    it_request_text,
    network_problem,
    normalize_authority,
    redirect_uri,
    validate_client_id,
    wrong_account_problem,
)
from mailhub.providers.imap_smtp.adapter import _map_errors, xoauth2_bytes

CID = "0a1b2c3d-1234-5678-9abc-0123456789ab"


def test_t_acc_01_ms_sasl_bytes_exact() -> None:
    raw = xoauth2_bytes("someone@example.com", "ya29.token")
    assert raw == b"user=someone@example.com\x01auth=Bearer ya29.token\x01\x01"
    # The form Microsoft documents, base64-encoded:
    assert base64.b64encode(raw) == base64.b64encode(
        b"user=someone@example.com\001auth=Bearer ya29.token\001\001"
    )


def test_t_acc_01_ms_client_id_guid_validation() -> None:
    assert validate_client_id(f"  {CID.upper()} ") == CID
    assert validate_client_id("{" + CID + "}") == CID
    for bad in ["", "abc", CID[:-1], CID + "0", CID.replace("-", ""), "zz" + CID[2:]]:
        with pytest.raises(ValidationError, match="GUID"):
            validate_client_id(bad)


def test_t_acc_01_ms_authority_normalized() -> None:
    assert normalize_authority("") == DEFAULT_AUTHORITY
    assert normalize_authority("organizations").endswith("/organizations")
    assert normalize_authority("Contoso.onmicrosoft.com") == (
        "https://login.microsoftonline.com/contoso.onmicrosoft.com"
    )
    assert normalize_authority(f"https://login.microsoftonline.com/{CID}/") == (
        f"https://login.microsoftonline.com/{CID}"
    )
    for bad in ["https://evil.example/common", "a/b", "not a tenant", "http://x"]:
        with pytest.raises(ValidationError):
            normalize_authority(bad)


def test_t_acc_01_ms_redirect_uri_matches_registration() -> None:
    assert REGISTERED_REDIRECT_URI == "http://localhost/auth/microsoft/callback"
    assert redirect_uri(8765) == "http://localhost:8765/auth/microsoft/callback"


def test_t_acc_01_ms_email_from_claims() -> None:
    assert email_from_claims({"preferred_username": "a@uni.ca"}) == ("a@uni.ca", "a@uni.ca")
    assert email_from_claims({"preferred_username": "n_x@uni.ca", "email": "N.X@uni.ca"}) == (
        "N.X@uni.ca",
        "n_x@uni.ca",
    )
    with pytest.raises(ValidationError):
        email_from_claims({"name": "No Mail"})


@pytest.mark.parametrize(
    ("error", "description", "kind"),
    [
        (
            "consent_required",
            "AADSTS65001: The user or administrator has not consented",
            "admin_consent",
        ),
        (
            "access_denied",
            "AADSTS90094: Admin consent is required for the permissions",
            "admin_consent",
        ),
        ("access_denied", "AADSTS90095: An administrator must approve", "admin_consent"),
        ("interaction_required", "Need admin approval to access this resource", "admin_consent"),
        ("consent_required", "", "admin_consent"),
        (
            "unauthorized_client",
            "AADSTS700016: Application with identifier was not found",
            "wrong_client_id",
        ),
        ("invalid_request", "AADSTS50011: The redirect URI does not match", "redirect_mismatch"),
        (
            "invalid_client",
            "AADSTS7000218: request body must contain client_assertion",
            "not_public_client",
        ),
        (
            "access_denied",
            "AADSTS50105: The signed in user is not assigned to a role",
            "user_not_assigned",
        ),
        (
            "invalid_request",
            "AADSTS50020: User account from identity provider does not exist",
            "wrong_account_type",
        ),
        (
            "access_denied",
            "AADSTS53003: Access has been blocked by Conditional Access",
            "blocked_by_policy",
        ),
        ("access_denied", "AADSTS65004: User declined to consent to access the app.", "cancelled"),
        ("access_denied", "The user has denied access to the scope requested", "cancelled"),
        ("invalid_grant", "AADSTS70008: The refresh token has expired", "expired"),
        ("interaction_required", "AADSTS50076: multi-factor authentication required", "expired"),
        ("server_error", "Something odd", "unknown"),
    ],
)
def test_t_acc_01_ms_error_mapping(error: str, description: str, kind: str) -> None:
    p = explain_sign_in_error(error, description, client_id=CID)
    assert p.kind == kind
    assert p.title and p.message


def test_t_acc_01_ms_admin_guidance_tells_it_what_to_approve() -> None:
    p = explain_sign_in_error("access_denied", "AADSTS90094: needs admin", client_id=CID)
    assert p.it_request is not None
    for needed in (CID, "mailhub", "IMAP.AccessAsUser.All", "SMTP.Send", "offline_access"):
        assert needed in p.it_request
    assert p.code == "AADSTS90094"
    assert it_request_text(CID) == p.it_request


def test_t_acc_01_ms_redirect_mismatch_shows_exact_uri() -> None:
    p = explain_sign_in_error("invalid_request", "AADSTS50011: mismatch")
    assert REGISTERED_REDIRECT_URI in p.message
    assert "Mobile and desktop" in p.message


def test_t_acc_01_ms_detail_is_shortened_plain_text() -> None:
    p = explain_sign_in_error("x", "AADSTS1: " + "<b>" * 500)
    assert p.detail is not None and len(p.detail) <= 300
    assert explain_sign_in_error("x", "").detail is None
    assert network_problem("boom").kind == "network"
    assert "b@x" in wrong_account_problem("a@x", "b@x").message


def test_t_acc_01_ms_smtp_auth_disabled_mapping() -> None:
    text = (
        b"5.7.139 Authentication unsuccessful, SmtpClientAuthentication is disabled for the Tenant."
    )
    p = explain_smtp_error(535, text)
    assert p is not None and p.kind == "smtp_disabled"
    locked = (
        "5.7.139 Authentication unsuccessful, user is locked by your organization's "
        "security defaults policy"
    )
    assert explain_smtp_error(535, locked) is not None
    assert (
        explain_smtp_error(535, "5.7.139 Authentication unsuccessful, the request did not meet")
        is None
    )
    assert explain_smtp_error(535, b"5.7.3 Authentication unsuccessful") is None
    assert explain_smtp_error(550, text.decode()) is None
    # Sending then fails for good with the explanation, not as "needs re-auth".
    mapped = _map_errors(smtplib.SMTPAuthenticationError(535, text))
    assert isinstance(mapped, Rejected) and "SMTP" in str(mapped)
