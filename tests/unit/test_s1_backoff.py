"""T-OUT-02 retry schedule and T-SYNC-10 rate limit + circuit breaker."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from mailhub.clock import FakeClock
from mailhub.domain.errors import ProviderUnavailable, RateLimited
from mailhub.sync.backoff import BreakerState, CircuitBreaker, next_retry

T0 = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)


def test_t_out_02_schedule() -> None:
    assert next_retry(1, T0) == T0 + timedelta(seconds=30)
    assert next_retry(2, T0) == T0 + timedelta(minutes=2)
    assert next_retry(3, T0) == T0 + timedelta(minutes=10)
    assert next_retry(4, T0) == T0 + timedelta(hours=1)
    assert next_retry(5, T0) is None  # then failed
    with pytest.raises(ValueError):
        next_retry(0, T0)


def test_t_sync_10_retry_after_honoured() -> None:
    assert next_retry(1, T0, retry_after=120) == T0 + timedelta(seconds=120)
    assert next_retry(3, T0, retry_after=5) == T0 + timedelta(minutes=10)  # never shorter


def test_t_sync_10_breaker_opens_and_half_opens() -> None:
    clock = FakeClock(T0)
    b = CircuitBreaker(clock)
    for _ in range(2):
        b.record_failure()
    assert b.state is BreakerState.CLOSED and b.allow()
    b.record_failure()
    assert b.state is BreakerState.OPEN and not b.allow()
    assert b.wait_time() == timedelta(minutes=5)
    clock.advance(timedelta(minutes=4, seconds=59))
    assert not b.allow()
    clock.advance(timedelta(seconds=1))
    assert b.state is BreakerState.HALF_OPEN and b.allow()
    b.record_failure()  # trial failed: open again for 5 minutes
    assert b.state is BreakerState.OPEN
    clock.advance(timedelta(minutes=5))
    b.record_success()
    assert b.state is BreakerState.CLOSED


def test_t_sync_10_success_resets_count() -> None:
    b = CircuitBreaker(FakeClock(T0))
    b.record_failure()
    b.record_failure()
    b.record_success()
    b.record_failure()
    b.record_failure()
    assert b.state is BreakerState.CLOSED


async def test_t_sync_10_worker_loop_waits_and_breaks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Worker run loop: RateLimited waits retry_after; 3 outages open the breaker for 5 minutes;
    after the cooldown one trial succeeds and the loop goes back to normal."""
    from mailhub.sync.worker import AccountWorker

    clock = FakeClock(T0)
    script: list[Any] = [
        RateLimited("slow down", retry_after=120),
        ProviderUnavailable("down"),
        ProviderUnavailable("down"),
        ProviderUnavailable("down"),
        "ok",
    ]
    sleeps: list[float] = []
    done = asyncio.Event()

    async def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        if seconds >= 60 and len(sleeps) > 4:
            clock.advance(timedelta(seconds=seconds))
        await asyncio.sleep(0)

    worker = AccountWorker.__new__(AccountWorker)
    worker.breaker = CircuitBreaker(clock)
    worker._sleep = sleeper
    worker.provider = None

    async def sync_once() -> bool:
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        done.set()
        raise asyncio.CancelledError

    async def close() -> None:
        return None

    monkeypatch.setattr(worker, "sync_once", sync_once)
    monkeypatch.setattr(worker, "close", close)
    with pytest.raises(asyncio.CancelledError):
        await worker.run()
    assert done.is_set()
    assert sleeps[0] == 120  # retry_after
    assert sleeps[1:4] == [30.0, 30.0, 30.0]  # back-off after each outage
    assert sleeps[4] == pytest.approx(300.0)  # breaker open: wait out the cooldown
    assert worker.breaker.state is BreakerState.HALF_OPEN
