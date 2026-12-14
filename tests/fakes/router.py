"""One httpx transport for many fakes, chosen by the request's host."""

from __future__ import annotations

from typing import Protocol

import httpx


class Fake(Protocol):
    def handle(self, request: httpx.Request) -> httpx.Response: ...


class HostRouter:
    """``HostRouter({"gmail.googleapis.com": fake_gmail, ...})``. ``.transport`` is the async
    transport for ``create_app(http_transport=...)`` and ``ApiClient``; ``.sync_transport`` is
    the same routing for blocking ``httpx.Client`` users (e.g. token refresh in a thread).
    Unknown hosts get 599 so a stray real network call fails loudly."""

    def __init__(self, fakes: dict[str, Fake] | None = None) -> None:
        self.fakes: dict[str, Fake] = dict(fakes or {})
        self.calls: list[tuple[str, str, str]] = []  # (method, host, path)

    def add(self, host: str, fake: Fake) -> None:
        self.fakes[host] = fake

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.calls.append((request.method, host, request.url.path))
        fake = self.fakes.get(host)
        if fake is None:
            return httpx.Response(599, json={"error": f"no fake for host {host}"})
        return fake.handle(request)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    @property
    def sync_transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


class Chain:
    """Several fakes on one host (e.g. Graph mail and Graph calendar on graph.microsoft.com):
    ``Chain(fake_a, fake_b)`` asks each in turn and returns the first answer that is not 404
    (or the first 404)."""

    def __init__(self, *fakes: Fake) -> None:
        self.fakes = list(fakes)

    def handle(self, request: httpx.Request) -> httpx.Response:
        first: httpx.Response | None = None
        for fake in self.fakes:
            resp = fake.handle(request)
            if resp.status_code != 404:
                return resp
            first = first or resp
        return first or httpx.Response(
            404, json={"error": {"code": "NotFound", "message": "no route"}}
        )
