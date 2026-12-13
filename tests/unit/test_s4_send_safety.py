"""Send safety rules (pure): confirmation checks, confirm tokens, settings, user intent."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from mailhub.domain.errors import ValidationError
from mailhub.domain.send_safety import (
    INTENT_MAX_AGE,
    OutgoingCheck,
    SendIntent,
    SendNotAuthorized,
    SendSettings,
    confirm_token,
    is_external,
    mentions_attachment,
    own_text,
    require_intent,
    send_warnings,
    token_matches,
)

NOW = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
OWN = frozenset({"concordia.ca", "gmail.com"})


def check(**kw: object) -> OutgoingCheck:
    base: dict[str, object] = {
        "to": ["ann@concordia.ca"],
        "cc": [],
        "bcc": [],
        "subject": "Hello",
        "body_text": "Hi Ann",
        "has_attachments": False,
        "own_domains": OWN,
        "from_account_id": 1,
    }
    base.update(kw)
    return OutgoingCheck(**base)  # type: ignore[arg-type]


def codes(c: OutgoingCheck, s: SendSettings | None = None) -> list[str]:
    return [w.code for w in send_warnings(c, s or SendSettings())]


def test_t_safe_02_no_warnings_for_an_ordinary_internal_mail() -> None:
    assert codes(check()) == []


def test_t_safe_02_external_recipients_listed() -> None:
    ws = send_warnings(
        check(to=["ann@concordia.ca", "bob@other.org"], bcc=["eve@x.net"]), SendSettings()
    )
    assert [w.code for w in ws] == ["external"]
    assert "2 recipients are outside" in ws[0].message
    assert "bob@other.org" in ws[0].message and "eve@x.net" in ws[0].message
    # Subdomains of an own domain are internal; case does not matter.
    assert not is_external("x@mail.Concordia.CA", OWN)
    assert is_external("x@notconcordia.ca", OWN)
    assert not is_external("no-at-sign", OWN)


def test_t_safe_02_many_recipients_over_threshold() -> None:
    many = [f"p{i}@concordia.ca" for i in range(11)]
    assert codes(check(to=many)) == ["many_recipients"]
    assert codes(check(to=many[:10])) == []
    assert codes(check(to=many[:4]), SendSettings(many_threshold=3)) == ["many_recipients"]


@pytest.mark.parametrize(
    "body",
    [
        "Please see the attached file",
        "The attachment has the numbers",
        "Enclosed you will find",
        "مرفق التقرير",
        "أرسلت المرفق أمس",
        "الوثيقة مرفقة",
    ],
)
def test_t_safe_02_attachment_mentioned_but_missing(body: str) -> None:
    assert codes(check(body_text=body)) == ["missing_attachment"]
    assert codes(check(body_text=body, has_attachments=True)) == []


def test_t_safe_02_attachment_words_in_quotes_and_signatures_do_not_count() -> None:
    body = "Thanks!\n\nOn Mon, 1 Dec 2026 at 10:00, Bob wrote:\n> see attached\n"
    assert not mentions_attachment(body)
    assert not mentions_attachment("Hi\n> attached is the file\nbye")
    assert not mentions_attachment("Hi\n-- \nAttachments are scanned")
    assert not mentions_attachment("FYI\n---------- Forwarded message ----------\nattached")
    assert own_text("a\n> b\nc") == "a\nc"
    assert mentions_attachment("I am attaching it")


def test_t_safe_02_empty_subject_and_other_account() -> None:
    assert codes(check(subject="   ")) == ["empty_subject"]
    ws = send_warnings(
        check(original_account_id=2, from_label="me@gmail.com", original_label="me@concordia.ca"),
        SendSettings(),
    )
    assert [w.code for w in ws] == ["other_account"]
    assert "me@gmail.com" in ws[0].message and "me@concordia.ca" in ws[0].message
    assert codes(check(original_account_id=1)) == []


def test_t_safe_02_each_check_can_be_turned_off() -> None:
    c = check(
        to=[f"p{i}@x.org" for i in range(12)],
        subject="",
        body_text="attached",
        original_account_id=5,
    )
    assert codes(c) == [
        "external",
        "many_recipients",
        "missing_attachment",
        "empty_subject",
        "other_account",
    ]
    off = SendSettings(
        check_external=False,
        check_many=False,
        check_attachment=False,
        check_subject=False,
        check_account=False,
    )
    assert codes(c, off) == []


def test_t_safe_02_confirm_token_binds_version_and_warnings() -> None:
    ws = send_warnings(check(subject=""), SendSettings())
    t = confirm_token(b"k", 7, 3, ws)
    assert token_matches(t, confirm_token(b"k", 7, 3, ws))
    assert not token_matches(t, confirm_token(b"k", 7, 4, ws))  # draft changed
    assert not token_matches(t, confirm_token(b"k", 8, 3, ws))  # another draft
    more = send_warnings(check(subject="", to=["x@y.org"]), SendSettings())
    assert not token_matches(t, confirm_token(b"k", 7, 3, more))  # new warning
    assert not token_matches(t, confirm_token(b"other", 7, 3, ws))
    assert not token_matches(None, t) and not token_matches("", t)


def test_settings_json_round_trip_and_fallbacks() -> None:
    s = SendSettings(undo_seconds=30, disabled_accounts=frozenset({3, 1}), check_many=False)
    assert SendSettings.from_json(s.to_json()) == s
    assert s.to_json()["disabled_accounts"] == [1, 3]
    assert SendSettings.from_json(None) == SendSettings()
    broken = SendSettings.from_json(
        {"undo_seconds": 7, "many_threshold": 0, "disabled": "yes", "disabled_accounts": ["a", 2]}
    )
    assert broken.undo_seconds == 10 and broken.many_threshold == 10 and not broken.disabled
    assert broken.disabled_accounts == frozenset({2})
    with pytest.raises(ValidationError):
        SendSettings(undo_seconds=7).validated()
    with pytest.raises(ValidationError):
        SendSettings(many_threshold=0).validated()


def test_t_safe_04_blocked_reasons() -> None:
    assert SendSettings().blocked(1) is None
    assert "all accounts" in (SendSettings(disabled=True).blocked(1) or "")
    s = SendSettings(disabled_accounts=frozenset({2}))
    assert s.blocked(1) is None and "this account" in (s.blocked(2) or "")


def test_t_safe_03_only_a_fresh_user_intent_is_accepted() -> None:
    ok = SendIntent(token="t" * 32, origin="compose", issued_at=NOW)
    assert require_intent(ok, NOW + timedelta(seconds=5)) is ok
    for bad in (None, "intent", object(), {"token": "t" * 32}):
        with pytest.raises(SendNotAuthorized):
            require_intent(bad, NOW)
    with pytest.raises(SendNotAuthorized, match="too old"):
        require_intent(ok, NOW + INTENT_MAX_AGE + timedelta(seconds=1))
    with pytest.raises(SendNotAuthorized):
        require_intent(SendIntent(token="short", origin="compose", issued_at=NOW), NOW)
    with pytest.raises(SendNotAuthorized):
        require_intent(SendIntent(token="t" * 32, origin="rule", issued_at=NOW), NOW)
    with pytest.raises(SendNotAuthorized):
        require_intent(
            SendIntent(token="t" * 32, origin="api", issued_at=NOW, trigger="scheduled"), NOW
        )
