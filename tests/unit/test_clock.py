from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from mailhub.clock import FakeClock, SystemClock


def test_system_clock_is_aware() -> None:
    assert SystemClock().now().tzinfo is not None


def test_fake_clock_advance_and_guards() -> None:
    c = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    c.advance(timedelta(minutes=10))
    assert c.now() == datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
    with pytest.raises(ValueError):
        c.advance(timedelta(seconds=-1))
    with pytest.raises(ValueError):
        FakeClock(datetime(2026, 1, 1))


def test_alembic_config_accepts_percent_in_url() -> None:
    """Windows temp paths render as sqlite:///C%3A/...; ConfigParser must not choke on them."""
    from mailhub.storage.db import alembic_config

    url = "sqlite:///C%3A/Users/x/mailhub.db"
    assert alembic_config(url).get_main_option("sqlalchemy.url") == url
