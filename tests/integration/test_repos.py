from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from mailhub.domain.errors import EmptyScopeError, ValidationError
from mailhub.storage.repos import AccountGroupRepo, SettingsRepo
from tests.fixtures.factories import AccountFactory, bind


def test_groups_crud_and_validation(db: Session) -> None:
    bind(db)
    a, b = AccountFactory(), AccountFactory()
    repo = AccountGroupRepo(db)
    g = repo.create(" Work ", [b.id, a.id, a.id])
    assert repo.list()[0][0].name == "Work" and repo.list()[0][1] == sorted([a.id, b.id])
    with pytest.raises(ValidationError):
        repo.create("Work", [a.id])
    with pytest.raises(ValidationError):
        repo.create("  ", [a.id])
    with pytest.raises(EmptyScopeError):
        repo.create("None", [])
    with pytest.raises(ValidationError):
        repo.create("Ghost", [9999])
    repo.delete(g.id)
    assert repo.list() == []


def test_t_flt_04_group_member_dropped_when_account_removed(db: Session) -> None:
    bind(db)
    a, b = AccountFactory(), AccountFactory()
    AccountGroupRepo(db).create("Work", [a.id, b.id])
    db.delete(b)
    db.flush()
    assert AccountGroupRepo(db).list()[0][1] == [a.id]


def test_settings_put_get(db: Session) -> None:
    repo = SettingsRepo(db)
    assert repo.get("x", 5) == 5
    repo.put("x", {"a": 1})
    repo.put("x", [1, 2])
    assert repo.get("x") == [1, 2]
