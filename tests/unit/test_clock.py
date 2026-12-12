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
