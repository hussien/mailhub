"""T-FLT-02: no query ever runs with an empty account scope."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import column, select, table

from mailhub.domain.errors import EmptyScopeError, ValidationError
from mailhub.domain.scope import AccountScope


def test_all_scope() -> None:
    s = AccountScope.all()
    assert s.is_all and s.contains(99) and s.to_param() == "all"


def test_of_and_contains() -> None:
    s = AccountScope.of(1, 3)
    assert not s.is_all and s.contains(3) and not s.contains(2)
    assert s.to_param() == "1,3"


@pytest.mark.parametrize(
    "build", [lambda: AccountScope.of(), lambda: AccountScope.from_iterable([])]
)
def test_t_flt_02_empty_selection_rejected(build) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(EmptyScopeError):
        build()


@pytest.mark.parametrize("raw", ["", ",", " , ,"])
def test_t_flt_02_empty_param_rejected(raw: str) -> None:
    with pytest.raises(EmptyScopeError):
        AccountScope.parse(raw)


@pytest.mark.parametrize("raw", [None, "all", "ALL", " all "])
def test_parse_all(raw: str | None) -> None:
    assert AccountScope.parse(raw).is_all


@pytest.mark.parametrize("raw", ["a", "1,b", "0", "-2", "1.5"])
def test_parse_invalid(raw: str) -> None:
    with pytest.raises(ValidationError):
        AccountScope.parse(raw)


def test_restrict_to_drops_removed_and_falls_back_to_all() -> None:
    assert AccountScope.of(1, 2).restrict_to({1, 3}) == AccountScope.of(1)
    assert AccountScope.of(2).restrict_to({1, 3}).is_all  # never empty


def test_apply_renders_in_clause() -> None:
    t = table("message", column("account_id"))
    sql = str(
        select(t)
        .where(AccountScope.of(5, 2).apply(t.c.account_id))
        .compile(compile_kwargs={"literal_binds": True})
    )
    assert "IN (2, 5)" in sql
    all_sql = str(
        select(t)
        .where(AccountScope.all().apply(t.c.account_id))
        .compile(compile_kwargs={"literal_binds": True})
    )
    assert "IN" not in all_sql


@given(st.sets(st.integers(min_value=1, max_value=10_000), min_size=1, max_size=50))
def test_param_round_trip(ids: set[int]) -> None:
    s = AccountScope.from_iterable(ids)
    assert AccountScope.parse(s.to_param()) == s


@given(
    st.sets(st.integers(min_value=1, max_value=50), min_size=1),
    st.sets(st.integers(min_value=1, max_value=50)),
)
def test_restrict_never_empty(selected: set[int], existing: set[int]) -> None:
    r = AccountScope.from_iterable(selected).restrict_to(existing)
    assert r.is_all or (r.ids and r.ids <= selected & existing)
