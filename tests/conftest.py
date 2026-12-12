from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from mailhub.clock import FakeClock
from mailhub.config import Settings
from mailhub.security.secrets import EncryptedFileSecretStore
from mailhub.storage.db import make_engine, make_sessionmaker, migrate
from mailhub.web.app import create_app
from mailhub.web.security import CSRF_COOKIE

TOKEN = "test-session-token-0123456789abcdef"
PORT = 8765
BASE_URL = f"http://127.0.0.1:{PORT}"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 3, 2, 9, 0, tzinfo=UTC))


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", port=PORT)


@pytest.fixture
def sessions(settings: Settings) -> Iterator[sessionmaker[Session]]:
    settings.ensure_dirs()
    engine = make_engine(settings.db_url)
    migrate(engine)
    yield make_sessionmaker(engine)
    engine.dispose()


@pytest.fixture
def db(sessions: sessionmaker[Session]) -> Iterator[Session]:
    with sessions() as s, s.begin():
        yield s


@pytest.fixture
def app(settings: Settings, clock: FakeClock):  # type: ignore[no-untyped-def]
    store = EncryptedFileSecretStore(settings.data_dir / "secrets")
    application = create_app(
        settings, clock=clock, secret_store=store, session_token=TOKEN, start_sync=False
    )
    yield application
    application.state.mh.engine.dispose()


def _client(app, host: str = "127.0.0.1") -> TestClient:  # type: ignore[no-untyped-def]
    return TestClient(app, base_url=BASE_URL, client=(host, 50123))


@pytest.fixture
def anon_client(app) -> TestClient:  # type: ignore[no-untyped-def]
    """Local client without a session."""
    return _client(app)


@pytest.fixture
def browser(app) -> TestClient:  # type: ignore[no-untyped-def]
    """A logged-in browser: has session and CSRF cookies, sends the CSRF header."""
    c = _client(app)
    r = c.get(f"/auth/launch?token={TOKEN}", follow_redirects=False)
    assert r.status_code == 303
    c.headers["X-CSRF-Token"] = c.cookies[CSRF_COOKIE]
    return c


@pytest.fixture
def remote_client(app) -> TestClient:  # type: ignore[no-untyped-def]
    return _client(app, host="192.168.1.50")
