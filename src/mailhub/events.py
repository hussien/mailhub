"""In-process event bus. The web layer forwards events to the browser over SSE (Sprint 2)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Event:
    kind: str  # mail.changed, sync.status, send.failed, op.failed, account.needs_reauth
    data: dict[str, Any] = field(default_factory=dict)


class EventBus:
    def __init__(self) -> None:
        self._subscribers: list[Callable[[Event], None]] = []
        self.history: list[Event] = []  # bounded log, useful for tests and the status page

    def subscribe(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        self._subscribers.append(fn)
        return lambda: self._subscribers.remove(fn)

    def queue(self) -> tuple[asyncio.Queue[Event], Callable[[], None]]:
        q: asyncio.Queue[Event] = asyncio.Queue(maxsize=1000)

        def put(e: Event) -> None:
            if not q.full():
                q.put_nowait(e)

        return q, self.subscribe(put)

    def publish(self, kind: str, **data: Any) -> None:
        event = Event(kind, data)
        self.history.append(event)
        del self.history[:-500]
        for fn in list(self._subscribers):
            fn(event)

    def kinds(self) -> list[str]:
        return [e.kind for e in self.history]
