"""CONC-4 (D-106): the ticker maps load once, and nobody reads them half-built.

``_load`` fetched SEC's ticker file, set ``_loaded``, and only then applied
the MongoDB ``companies`` overrides. A second thread could see ``_loaded``
in between and resolve a ticker to SEC's CIK instead of ours, and threads
starting together each fetched the file.
"""

from __future__ import annotations

import threading

import pytest

from gotham.infrastructure.sec import ticker_resolver as tr


class _Response:
    def raise_for_status(self):
        pass

    def json(self):
        return {"0": {"cik_str": 1, "ticker": "XOM", "title": "SEC entity"}}


class _Companies:
    def __init__(self, gate: threading.Event):
        self.gate = gate

    def find(self, *_a, **_k):
        self.gate.wait(2)  # the override is slow to arrive
        return [{"cik": "0000034088", "ticker_symbol": "XOM", "name": "Exxon"}]


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.setattr(tr, "_ticker_to_cik", {})
    monkeypatch.setattr(tr, "_cik_to_ticker", {})
    monkeypatch.setattr(tr, "_cik_to_name", {})
    monkeypatch.setattr(tr, "_loaded", False)
    fetches: list[int] = []

    def get(*_a, **_k):
        fetches.append(1)
        return _Response()

    monkeypatch.setattr(tr.requests, "get", get)
    from gotham.infrastructure.sec import rate_limiter

    monkeypatch.setattr(rate_limiter._global_rate_limiter, "acquire", lambda: None)
    gate = threading.Event()
    db = type("DB", (), {"companies": _Companies(gate)})()
    from gotham.infrastructure.storage.mongo import client

    monkeypatch.setattr(client, "get_database", lambda *a, **k: db)
    return fetches, gate


def test_concurrent_readers_wait_for_the_overrides_and_fetch_once(fresh):
    fetches, gate = fresh
    seen: list[str] = []

    def read():
        seen.append(tr.get_ticker_to_cik().get("XOM", "?"))

    first = threading.Thread(target=read)
    first.start()
    while not fetches:  # first reader is inside the load
        threading.Event().wait(0.005)
    second = threading.Thread(target=read)
    second.start()
    threading.Event().wait(0.1)
    gate.set()
    first.join(5)
    second.join(5)
    assert seen == ["0000034088", "0000034088"]
    assert fetches == [1]


def test_a_failed_load_is_tried_again(fresh, monkeypatch):
    fetches, gate = fresh
    gate.set()

    def down(*_a, **_k):
        fetches.append(1)
        raise ConnectionError("sec down")

    monkeypatch.setattr(tr.requests, "get", down)
    from gotham.infrastructure.storage.mongo import client

    def no_db(*_a, **_k):
        raise ConnectionError("mongo down")

    monkeypatch.setattr(client, "get_database", no_db)
    assert tr.get_ticker_to_cik() == {}
    assert tr.get_ticker_to_cik() == {}
    assert fetches == [1, 1]  # not marked loaded, so retried
