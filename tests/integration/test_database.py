"""Schema: migrations match models, FTS5 works, foreign keys cascade, scope filters queries."""

from __future__ import annotations

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from mailhub.domain.scope import AccountScope
from mailhub.storage.models import Base, Message
from mailhub.storage.repos import AccountRepo
from tests.fixtures.factories import AccountFactory, MessageFactory, bind


def test_migrations_match_models(sessions: sessionmaker[Session]) -> None:
    with sessions() as s:
        ctx = MigrationContext.configure(s.connection())
        diff = [d for d in compare_metadata(ctx, Base.metadata) if "message_fts" not in str(d)]
    assert diff == []


def test_fts5_index_searches_arabic_and_latin(db: Session) -> None:
    db.execute(
        text(
            "INSERT INTO message_fts(rowid, subject, sender, recipients, body, attachment_names) "
            "VALUES (1, 'Café invoice', 'a@x', 'b@y', 'تقرير المشروع', 'report.pdf')"
        )
    )
    hits = db.execute(text("SELECT rowid FROM message_fts WHERE message_fts MATCH 'cafe'")).all()
    assert hits == [(1,)]
    hits = db.execute(text("SELECT rowid FROM message_fts WHERE message_fts MATCH 'المشروع'")).all()
    assert hits == [(1,)]


def test_deleting_account_cascades(db: Session) -> None:
    bind(db)
    m = MessageFactory()
    acct_id = m.account_id
    db.execute(text("DELETE FROM account WHERE id = :i"), {"i": acct_id})
    assert db.query(Message).count() == 0


def test_scope_filters_account_queries(db: Session) -> None:
    bind(db)
    a, b, c = AccountFactory(), AccountFactory(), AccountFactory()
    repo = AccountRepo(db)
    assert [x.id for x in repo.list(AccountScope.of(a.id, c.id))] == [a.id, c.id]
    assert len(repo.list(AccountScope.all())) == 3
    assert b.id not in [x.id for x in repo.list(AccountScope.of(a.id))]
