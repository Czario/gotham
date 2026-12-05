"""In-memory fakes for external services (MongoDB, Redis, SEC HTTP)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

import requests


def mongo_client():
    """A fresh in-memory ``pymongo.MongoClient`` look-alike (mongomock)."""
    import mongomock

    return mongomock.MongoClient()


def redis_client():
    """A fresh in-memory Redis (fakeredis) with ``decode_responses=True``."""
    import fakeredis

    return fakeredis.FakeRedis(decode_responses=True)


@dataclass
class FakeResponse:
    status_code: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    url: str = ""

    @property
    def content(self) -> bytes:
        return self.body

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            err = requests.HTTPError(f"{self.status_code} for {self.url}")
            err.response = self  # type: ignore[assignment]
            raise err

    def iter_content(self, chunk_size: int = 8192):
        for i in range(0, len(self.body), chunk_size):
            yield self.body[i : i + chunk_size]

    def close(self) -> None:  # pragma: no cover - API parity
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeHttp:
    """Routes ``requests`` calls to canned responses; records every request.

    Routes match on ``(METHOD, host + path)`` prefix.  Unmatched requests raise
    so tests never silently fall through to the network.
    """

    def __init__(self) -> None:
        self.routes: list[
            tuple[str, str, Callable[[str, dict], FakeResponse] | FakeResponse]
        ] = []
        self.requests: list[dict[str, Any]] = []

    def add(
        self,
        method: str,
        url_prefix: str,
        response: FakeResponse | Callable[[str, dict], FakeResponse],
    ) -> None:
        self.routes.append((method.upper(), url_prefix, response))

    def json(
        self, url_prefix: str, data: Any, status: int = 200, method: str = "GET"
    ) -> None:
        self.add(
            method,
            url_prefix,
            FakeResponse(
                status, json.dumps(data).encode(), {"Content-Type": "application/json"}
            ),
        )

    def handle(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append(
            {
                "method": method.upper(),
                "url": url,
                **{
                    k: v
                    for k, v in kwargs.items()
                    if k in ("headers", "params", "timeout")
                },
            }
        )
        parsed = urlparse(url)
        target = f"{parsed.netloc}{parsed.path}"
        for m, prefix, resp in self.routes:
            p = urlparse(prefix) if "://" in prefix else None
            pref = f"{p.netloc}{p.path}" if p else prefix
            if m == method.upper() and target.startswith(pref):
                r = resp(url, kwargs) if callable(resp) else resp
                r.url = url
                return r
        raise AssertionError(f"FakeHttp: unexpected {method.upper()} {url}")

    def install(self, monkeypatch) -> "FakeHttp":
        def session_request(_self, method, url, **kw):
            return self.handle(method, url, **kw)

        monkeypatch.setattr(requests.Session, "request", session_request)
        for verb in ("get", "post", "head"):
            monkeypatch.setattr(
                requests, verb, lambda url, _v=verb, **kw: self.handle(_v, url, **kw)
            )
        return self
