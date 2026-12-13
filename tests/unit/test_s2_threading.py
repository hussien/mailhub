"""Threading rules (MAIL-2): T-MAIL-02 unit part."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import permutations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mailhub.domain.threading import (
    ThreadItem,
    build_threads,
    is_reply_subject,
    normalize_subject,
    parse_ids,
    thread_of,
)

T0 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)


def item(
    row: int,
    mid: str,
    *,
    subject: str = "Plan",
    refs: str = "",
    irt: str | None = None,
    account: int = 1,
    minutes: int | None = None,
) -> ThreadItem:
    return ThreadItem(
        id=row,
        account_id=account,
        message_id=mid,
        in_reply_to=irt,
        references=parse_ids(refs),
        subject=subject,
        date=T0 + timedelta(minutes=row if minutes is None else minutes),
    )


def groups(items: list[ThreadItem]) -> set[frozenset[int]]:
    keys = build_threads(items)
    out: dict[str, set[int]] = {}
    for row, key in keys.items():
        out.setdefault(key, set()).add(row)
    return {frozenset(v) for v in out.values()}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Re: Plan", "plan"),
        ("RE: plan", "plan"),
        ("re:plan", "plan"),
        ("Fwd: Plan", "plan"),
        ("FW: Plan", "plan"),
        ("AW: Plan", "plan"),
        ("WG: Plan", "plan"),
        ("SV: Plan", "plan"),
        ("Re[2]: Plan", "plan"),
        ("Re(3): Plan", "plan"),
        ("Re: Fwd: AW: RE:  Plan", "plan"),
        ("  Re :   The   big\tPLAN  ", "the big plan"),
        ("[team] Re: Plan", "plan"),
        ("Re\N{FULLWIDTH COLON} Plan", "plan"),
        ("Plan", "plan"),
        ("Reply needed", "reply needed"),  # "Re" inside a word is not a prefix
        ("Fwdly yours", "fwdly yours"),
        ("[team] Plan", "[team] plan"),  # a list tag alone is kept
        ("", ""),
        ("Re:", ""),
    ],
)
def test_t_mail_02_subject_prefix_normalization(raw: str, expected: str) -> None:
    assert normalize_subject(raw) == expected


def test_t_mail_02_reply_subject_detection() -> None:
    assert is_reply_subject("Re: x") and is_reply_subject("AW: x") and is_reply_subject("Fwd: x")
    assert not is_reply_subject("Report") and not is_reply_subject("x") and not is_reply_subject("")


def test_t_mail_02_parse_ids_ignores_garbage_and_duplicates() -> None:
    assert parse_ids("<a@x> junk <b@x>  <a@x>") == ("<a@x>", "<b@x>")
    assert parse_ids("no-brackets@example.com") == ()
    assert parse_ids(None) == ()


def test_t_mail_02_threads_by_references_and_in_reply_to() -> None:
    items = [
        item(1, "<a@x>"),
        item(2, "<b@x>", subject="Re: Plan", refs="<a@x>", irt="<a@x>"),
        item(3, "<c@x>", subject="Re: Plan", irt="<b@x>"),  # only In-Reply-To
        item(4, "<d@x>", subject="Re: Plan", refs="<a@x> <b@x> <c@x>"),
        item(5, "<e@x>", subject="Other"),
    ]
    assert groups(items) == {frozenset({1, 2, 3, 4}), frozenset({5})}
    keys = build_threads(items)
    assert keys[1] == "1:<a@x>"


def test_t_mail_02_order_of_arrival_does_not_matter() -> None:
    items = [
        item(1, "<a@x>"),
        item(2, "<b@x>", subject="Re: Plan", irt="<a@x>"),
        item(3, "<c@x>", subject="Re: Plan", irt="<b@x>"),
    ]
    for perm in permutations(items):
        assert groups(list(perm)) == {frozenset({1, 2, 3})}
        assert len(set(build_threads(list(perm)).values())) == 1


def test_t_mail_02_missing_parent_still_groups_through_shared_root() -> None:
    # The root is outside the sync window; both replies reference it.
    items = [
        item(1, "<b@x>", subject="Re: Plan", refs="<root@x>"),
        item(2, "<c@x>", subject="Re: Plan", refs="<root@x> <b@x>"),
    ]
    assert groups(items) == {frozenset({1, 2})}
    assert set(build_threads(items).values()) == {"1:<root@x>"}


def test_t_mail_02_broken_references_fall_back_to_subject() -> None:
    items = [
        item(1, "<a@x>", subject="Budget 2026"),
        item(2, "<b@x>", subject="Re: Budget 2026", refs="<a@x>"),
        # References header was mangled by a client: no usable ids
        item(3, "<c@x>", subject="RE:  budget   2026", refs="garbage-without-brackets"),
        # points to an id nobody has (a broken client invented it)
        item(4, "<d@x>", subject="AW: Budget 2026", refs="<invented@nowhere>"),
        item(5, "<e@x>", subject="Budget 2026"),  # a new conversation with the same subject
    ]
    g = groups(items)
    # 3 and 4 join the closest earlier conversation: the one started by 1 (5 is later than both)
    assert frozenset({1, 2, 3, 4}) in g
    assert frozenset({5}) in g


def test_t_mail_02_subject_fallback_picks_closest_earlier_conversation() -> None:
    items = [
        item(1, "<a@x>", subject="Weekly", minutes=0),
        item(2, "<b@x>", subject="Weekly", minutes=60),
        item(3, "<c@x>", subject="Re: Weekly", minutes=90),
    ]
    assert groups(items) == {frozenset({1}), frozenset({2, 3})}


def test_t_mail_02_no_subject_merge_without_reply_prefix() -> None:
    items = [item(1, "<a@x>", subject="Hello"), item(2, "<b@x>", subject="Hello")]
    assert groups(items) == {frozenset({1}), frozenset({2})}


def test_t_mail_02_reply_before_any_thread_stays_alone() -> None:
    items = [
        item(1, "<a@x>", subject="Re: Plan", minutes=0),
        item(2, "<b@x>", subject="Plan", minutes=10),
    ]
    assert groups(items) == {frozenset({1}), frozenset({2})}


def test_t_mail_02_orphan_replies_with_same_subject_group_together() -> None:
    items = [
        item(1, "<a@x>", subject="Re: Lunch"),
        item(2, "<b@x>", subject="Re: Lunch"),
    ]
    assert groups(items) == {frozenset({1, 2})}


def test_t_mail_02_empty_subject_never_merges() -> None:
    items = [item(1, "<a@x>", subject=""), item(2, "<b@x>", subject="Re:")]
    assert groups(items) == {frozenset({1}), frozenset({2})}


def test_t_mail_02_threads_never_cross_accounts() -> None:
    items = [
        item(1, "<a@x>", account=1),
        item(2, "<b@x>", subject="Re: Plan", refs="<a@x>", account=2),
        item(3, "<a@x>", account=2),  # the same Message-ID delivered to account 2
        item(4, "<c@x>", subject="Re: Plan", account=1),  # subject fallback stays in account 1
        item(5, "<d@x>", subject="Re: Plan", refs="junk", account=3),
    ]
    keys = build_threads(items)
    assert groups(items) == {frozenset({1, 4}), frozenset({2, 3}), frozenset({5})}
    assert keys[1].startswith("1:") and keys[2].startswith("2:") and keys[1] != keys[3]


def test_t_mail_02_cycles_and_self_references_are_harmless() -> None:
    items = [
        item(1, "<a@x>", refs="<b@x> <a@x>", irt="<a@x>"),  # refers to itself and to 2
        item(2, "<b@x>", subject="Re: Plan", refs="<a@x>", irt="<b@x>"),  # cycle back to 1
        item(3, "<c@x>", subject="Solo", refs="<c@x>", irt="<c@x>"),  # only itself
    ]
    assert groups(items) == {frozenset({1, 2}), frozenset({3})}
    # a message referencing only itself has no valid links, like a missing header
    assert items[2].links() == ()


def test_t_mail_02_missing_ids_and_duplicates_in_folders() -> None:
    items = [
        item(1, "<a@x>"),
        item(2, "<a@x>", minutes=5),  # same message in Inbox and Sent of one account
        item(3, "<b@x>", subject="Re: Plan", irt="<a@x>"),
    ]
    assert groups(items) == {frozenset({1, 2, 3})}


def test_t_mail_02_thread_of_returns_date_order() -> None:
    items = [
        item(3, "<c@x>", subject="Re: Plan", irt="<b@x>", minutes=30),
        item(1, "<a@x>", minutes=0),
        item(2, "<b@x>", subject="Re: Plan", irt="<a@x>", minutes=10),
        item(9, "<z@x>", subject="Else"),
    ]
    assert [m.id for m in thread_of(items, 3)] == [1, 2, 3]
    assert thread_of(items, 42) == []


@given(
    st.lists(
        st.tuples(
            st.integers(1, 2),
            st.integers(0, 6),
            st.lists(st.integers(0, 6), max_size=3),
            st.sampled_from(["Plan", "Re: Plan", "Other", "Fwd: Other", ""]),
        ),
        max_size=12,
    )
)
def test_t_mail_02_property_every_message_gets_one_account_local_key(
    raw: list[tuple[int, int, list[int], str]],
) -> None:
    items = [
        item(
            i + 1,
            f"<m{mid}@x>",
            refs=" ".join(f"<m{r}@x>" for r in refs),
            subject=subj,
            account=acct,
        )
        for i, (acct, mid, refs, subj) in enumerate(raw)
    ]
    keys = build_threads(items)
    assert set(keys) == {i.id for i in items}
    for i in items:
        assert keys[i.id].startswith(f"{i.account_id}:")
    # deterministic regardless of input order
    assert build_threads(list(reversed(items))) == keys
