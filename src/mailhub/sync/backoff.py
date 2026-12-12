"""Retry schedule and per-account circuit breaker (T-OUT-02, T-SYNC-10)."""

from __future__ import annotations

import enum
from datetime import datetime, timedelta

from mailhub.clock import Clock

RETRY_SCHEDULE: tuple[timedelta, ...] = (
    timedelta(seconds=30),
    timedelta(minutes=2),
    timedelta(minutes=10),
    timedelta(hours=1),
)


def next_retry(attempts: int, now: datetime, retry_after: float | None = None) -> datetime | None:
    """When to retry after ``attempts`` failures, or None when the operation has failed for good.

    A server's Retry-After wins when it asks for a longer wait than the schedule.
    """
    if attempts < 1:
        raise ValueError("attempts counts failures and starts at 1")
    if attempts > len(RETRY_SCHEDULE):
        return None
    delay = RETRY_SCHEDULE[attempts - 1]
    if retry_after is not None:
        delay = max(delay, timedelta(seconds=retry_after))
    return now + delay


class BreakerState(enum.StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Opens after ``threshold`` consecutive unavailability errors; one trial after ``cooldown``."""

    def __init__(
        self, clock: Clock, threshold: int = 3, cooldown: timedelta = timedelta(minutes=5)
    ) -> None:
        self._clock = clock
        self._threshold = threshold
        self._cooldown = cooldown
        self._failures = 0
        self._opened_at: datetime | None = None

    @property
    def state(self) -> BreakerState:
        if self._opened_at is None:
            return BreakerState.CLOSED
        if self._clock.now() - self._opened_at >= self._cooldown:
            return BreakerState.HALF_OPEN
        return BreakerState.OPEN

    def allow(self) -> bool:
        return self.state is not BreakerState.OPEN

    def wait_time(self) -> timedelta:
        if self._opened_at is None:
            return timedelta(0)
        return max(timedelta(0), self._opened_at + self._cooldown - self._clock.now())

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        if self.state is BreakerState.HALF_OPEN:
            self._opened_at = self._clock.now()  # trial failed: open again
            return
        self._failures += 1
        if self._failures >= self._threshold:
            self._opened_at = self._clock.now()
