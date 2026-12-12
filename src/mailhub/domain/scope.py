"""AccountScope: every query in mailhub is filtered by one. An empty scope is impossible."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, true

from mailhub.domain.errors import EmptyScopeError, ValidationError


@dataclass(frozen=True, slots=True)
class AccountScope:
    """Either all accounts (``ids is None``) or a non-empty set of account ids."""

    ids: frozenset[int] | None

    def __post_init__(self) -> None:
        if self.ids is not None:
            if not self.ids:
                raise EmptyScopeError("select at least one account")
            if any(not isinstance(i, int) or isinstance(i, bool) or i <= 0 for i in self.ids):
                raise ValidationError("account ids must be positive integers")

    @classmethod
    def all(cls) -> AccountScope:
        return cls(None)

    @classmethod
    def of(cls, *ids: int) -> AccountScope:
        return cls(frozenset(ids))

    @classmethod
    def from_iterable(cls, ids: Iterable[int]) -> AccountScope:
        return cls(frozenset(ids))

    @classmethod
    def parse(cls, raw: str | None) -> AccountScope:
        """Parse the ``accounts=`` query value: ``all`` (or missing) or ``1,3,5``."""
        if raw is None or raw.strip().lower() == "all":
            return cls.all()
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if not parts:
            raise EmptyScopeError("select at least one account")
        try:
            return cls(frozenset(int(p) for p in parts))
        except ValueError as exc:
            raise ValidationError(f"invalid account list: {raw!r}") from exc

    @property
    def is_all(self) -> bool:
        return self.ids is None

    def contains(self, account_id: int) -> bool:
        return self.ids is None or account_id in self.ids

    def restrict_to(self, existing: Iterable[int]) -> AccountScope:
        """Drop ids that no longer exist (e.g. a removed account). Falls back to All if none left.

        Returns the narrowed scope; callers show a notice when the result differs.
        """
        if self.ids is None:
            return self
        kept = self.ids & frozenset(existing)
        return AccountScope(kept) if kept else AccountScope.all()

    def apply(self, column: Any) -> ColumnElement[bool]:
        """SQL condition: ``column IN (ids)``, or always-true for All."""
        if self.ids is None:
            return true()
        return column.in_(sorted(self.ids))  # type: ignore[no-any-return]

    def to_param(self) -> str:
        return "all" if self.ids is None else ",".join(str(i) for i in sorted(self.ids))
