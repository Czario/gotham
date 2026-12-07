"""Characterization: the earnings CLI's SEC company registry (C11c, DUP-15).

Recorded on ``earnings_agents/registry.py`` before it merged into
``infrastructure/sec/ticker_resolver.py`` (D-64): lookups by CIK and ticker,
the disk cache (fresh cache read, stale cache refetched and rewritten), the
cache location at ``<repo>/data/reference`` and the request it sends.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

SEC = {
    "0": {"cik_str": 320193, "ticker": "aapl", "title": "Apple Inc."},
    "1": {"cik_str": 789019, "ticker": "MSFT", "title": " Microsoft Corp "},
    "2": {"cik_str": 0, "ticker": "ZERO", "title": "No CIK"},
    "3": {"cik_str": 1111, "ticker": "", "title": "No ticker"},
    "4": {"cik_str": 2222, "ticker": "AAPL", "title": "Newer Apple CIK"},
}


def _module():
    from gotham.infrastructure.sec import ticker_resolver as mod

    return mod


@pytest.fixture
def registry(monkeypatch, tmp_path):
    mod = _module()
    calls = []

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return SEC

    def fake_get(url, headers, timeout):
        calls.append({"url": url, "headers": headers, "timeout": timeout})
        return Resp()

    cache = tmp_path / "sec_company_tickers.json"
    monkeypatch.setattr(mod, "_index", None)
    monkeypatch.setattr(mod, "_cache_path", lambda: cache)
    monkeypatch.setattr(mod.requests, "get", fake_get)
    return mod, cache, calls


def test_cache_path_is_the_repo_data_reference_dir():
    assert (
        _module()._cache_path()
        == REPO / "data" / "reference" / "sec_company_tickers.json"
    )


def test_lookups_fetch_once_and_write_the_cache(registry):
    mod, cache, calls = registry
    assert mod.lookup_by_cik("320193") == {
        "cik": "0000320193",
        "ticker": "AAPL",
        "company_name": "Apple Inc.",
    }
    assert mod.lookup_by_ticker("aapl") == {
        "cik": "0000002222",
        "ticker": "AAPL",
        "company_name": "Newer Apple CIK",
    }
    assert mod.lookup_by_cik("0000789019")["company_name"] == "Microsoft Corp"
    assert mod.lookup_by_cik("1111") is None
    assert mod.lookup_by_ticker("ZERO") is None
    assert mod.lookup_by_ticker("nope") is None
    with pytest.raises(ValueError):
        mod.lookup_by_cik("abc")
    assert len(calls) == 1
    assert calls[0]["url"] == "https://www.sec.gov/files/company_tickers.json"
    assert calls[0]["headers"] == {
        "User-Agent": os.environ["SEC_USER_AGENT"],  # KB-23 (D-115)
        "Accept-Encoding": "gzip, deflate",
    }
    assert json.loads(cache.read_text()) == SEC


def test_a_fresh_cache_is_read_and_a_stale_one_refetched(registry):
    mod, cache, calls = registry
    cache.write_text(
        json.dumps({"0": {"cik_str": 5, "ticker": "C", "title": "Cached"}})
    )
    assert mod.lookup_by_ticker("C")["company_name"] == "Cached"
    assert calls == []

    mod._index = None
    old = time.time() - 86_401
    os.utime(cache, (old, old))
    assert mod.lookup_by_ticker("C") is None
    assert len(calls) == 1


def test_an_unwritable_cache_still_builds_the_index(registry, monkeypatch):
    mod, cache, calls = registry
    monkeypatch.setattr(mod, "_cache_path", lambda: cache.parent / "missing" / "x.json")
    assert mod.lookup_by_ticker("MSFT")["cik"] == "0000789019"
    assert len(calls) == 1


def test_the_index_built_while_waiting_for_the_lock_is_used(registry, monkeypatch):
    mod, cache, calls = registry
    built = {
        "ticker_to_cik": {"X": "1"},
        "cik_to_ticker": {},
        "cik_to_company_name": {},
    }

    class Lock:
        def __enter__(self):
            mod._index = built  # another thread finished first

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(mod, "_lock", Lock())
    assert mod._build_index() is built
    assert calls == []
