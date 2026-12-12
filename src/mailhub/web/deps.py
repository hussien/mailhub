from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Query, Request
from sqlalchemy.orm import Session

from mailhub.domain.scope import AccountScope


def get_session(request: Request) -> Iterator[Session]:
    factory = request.app.state.mh.sessions
    with factory() as session, session.begin():
        yield session


def get_scope(accounts: Annotated[str | None, Query()] = None) -> AccountScope:
    return AccountScope.parse(accounts)


DbSession = Annotated[Session, Depends(get_session)]
Scope = Annotated[AccountScope, Depends(get_scope)]
