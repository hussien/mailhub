"""factory_boy builders. Call ``bind(session)`` before use."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import factory
from sqlalchemy.orm import Session

from mailhub.storage.models import Account, AccountKind, Folder, Message

BASE_TIME = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


class _Base(factory.alchemy.SQLAlchemyModelFactory):  # type: ignore[misc]
    class Meta:
        abstract = True
        sqlalchemy_session_persistence = "flush"


class AccountFactory(_Base):
    class Meta:
        model = Account

    kind = AccountKind.IMAP
    email = factory.Sequence(lambda n: f"user{n}@example.org")
    display_name = factory.Sequence(lambda n: f"Account {n}")
    color = "#3b82f6"
    config = factory.LazyFunction(dict)
    secret_ref = factory.Sequence(lambda n: f"acct-test-{n}")
    created_at = BASE_TIME


class FolderFactory(_Base):
    class Meta:
        model = Folder

    account = factory.SubFactory(AccountFactory)
    remote_id = "INBOX"
    name = "Inbox"
    role = "inbox"


class MessageFactory(_Base):
    class Meta:
        model = Message

    folder = factory.SubFactory(FolderFactory)
    account_id = factory.SelfAttribute("folder.account_id")
    folder_id = factory.SelfAttribute("folder.id")
    remote_id = factory.Sequence(lambda n: str(n + 1))
    message_id_header = factory.Sequence(lambda n: f"<msg{n}@example.org>")
    subject = factory.Sequence(lambda n: f"Subject {n}")
    from_addr = "sender@example.com"
    date = factory.Sequence(lambda n: BASE_TIME - timedelta(minutes=n))

    @classmethod
    def _create(cls, model_class: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs.pop("folder", None)
        return super()._create(model_class, *args, **kwargs)


def bind(session: Session) -> None:
    for f in (AccountFactory, FolderFactory, MessageFactory):
        f._meta.sqlalchemy_session = session
