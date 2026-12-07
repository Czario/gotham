"""Pin ticker_resolver's load-once cache with the SEC list and the DB override.

Other tests touch this module's process-wide cache in varying order, so its
coverage moved between runs; this test resets the cache and covers it fully.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from gotham.infrastructure.sec import ticker_resolver as tr


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


@pytest.fixture
def fresh_cache(monkeypatch):
    for name in ("_ticker_to_cik", "_cik_to_ticker", "_cik_to_name"):
        monkeypatch.setattr(tr, name, {})
    monkeypatch.setattr(tr, "_loaded", False)
    from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter

    monkeypatch.setattr(_global_rate_limiter, "acquire", lambda: None)
    return tr


def _db(companies):
    return SimpleNamespace(companies=SimpleNamespace(find=lambda *a, **k: companies))


def test_sec_list_then_db_override(fresh_cache, monkeypatch):
    calls = []

    def fake_get(url, headers, timeout):
        calls.append((url, headers, timeout))
        return _Resp(
            {
                "0": {"cik_str": 320193, "ticker": "aapl", "title": "Apple Inc."},
                "1": {"cik_str": 1, "ticker": "XOM"},
            }
        )

    companies = [
        {"cik": None, "ticker_symbol": "SKIP"},
        {
            "cik": "34088",
            "ticker_symbol": "xom",
            "name": "Exxon Mobil",
            "market_info": {"tickers": ["XOM.B", ""]},
        },
    ]
    monkeypatch.setattr(tr.requests, "get", fake_get)
    monkeypatch.setattr(
        "gotham.infrastructure.storage.mongo.client.get_database",
        lambda *a, **k: _db(companies),
    )
    assert tr.resolve_ticker("aapl") == "0000320193"
    assert tr.resolve_ticker("XOM") == "0000034088"  # DB wins over SEC
    assert tr.resolve_cik("34088") == "XOM"
    assert tr.resolve_cik("0000000001") == "XOM"
    assert tr.resolve_cik("999") is None
    assert tr.get_cik_to_name() == {
        "0000320193": "Apple Inc.",
        "0000000001": "",
        "0000034088": "Exxon Mobil",
    }
    assert tr.get_ticker_to_cik()["XOM.B"] == "0000034088"
    assert tr.get_cik_to_ticker()["0000320193"] == "AAPL"
    assert calls == [
        # KB-23 (D-115): SEC_USER_AGENT (set in the test env), not the default
        (tr._SEC_TICKERS_URL, {"User-Agent": os.environ["SEC_USER_AGENT"]}, 30)
    ]  # loaded once


def test_both_sources_failing_leaves_cache_unloaded(fresh_cache, monkeypatch):
    def boom(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(tr.requests, "get", boom)
    monkeypatch.setattr("gotham.infrastructure.storage.mongo.client.get_database", boom)
    assert tr.resolve_ticker("AAPL") is None
    assert tr._loaded is False


def test_db_company_without_ticker_or_name_adds_nothing(fresh_cache, monkeypatch):
    def fake_get(url, headers, timeout):
        return _Resp({})

    monkeypatch.setattr(tr.requests, "get", fake_get)
    monkeypatch.setattr(
        "gotham.infrastructure.storage.mongo.client.get_database",
        lambda *a, **k: _db([{"cik": "5"}]),
    )
    assert tr.get_ticker_to_cik() == {}
    assert tr.get_cik_to_name() == {}
