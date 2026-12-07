"""KB-27 (D-131): every SEC request site draws from the one shared bucket.

These sites had no limiter at all before: the ticker list download, the XBRL
directory/HEAD probes and the document fetcher for sec.gov URLs.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gotham.infrastructure.sec import rate_limiter


@pytest.fixture
def acquired(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(
        rate_limiter._global_rate_limiter, "acquire", lambda: calls.append(1)
    )
    return calls


def _response(status=200, body=b"{}"):
    return SimpleNamespace(
        status_code=status,
        headers={},
        is_redirect=False,
        text=body.decode(),
        json=lambda: {},
        raise_for_status=lambda: None,
        iter_content=lambda chunk_size: [body],
        close=lambda: None,
    )


def test_document_fetcher_limits_sec_urls_only(acquired, monkeypatch):
    from gotham.infrastructure.documents import http_fetch

    monkeypatch.setattr(
        http_fetch, "default_policy", lambda: SimpleNamespace(check=lambda url: None)
    )
    monkeypatch.setattr(http_fetch.requests, "request", lambda *a, **k: _response())
    http_fetch.get("https://www.sec.gov/Archives/edgar/data/1/x.htm", sec=True)
    assert acquired == [1]
    http_fetch.get("https://ir.example.com/release.htm")
    assert acquired == [1]


def test_ticker_list_download_is_limited(acquired, monkeypatch):
    from gotham.infrastructure.sec import ticker_resolver

    monkeypatch.setattr(ticker_resolver.requests, "get", lambda *a, **k: _response())
    assert ticker_resolver._fetch_from_sec() == {}
    assert acquired == [1]


def test_xbrl_directory_and_head_probes_are_limited(acquired, monkeypatch):
    from gotham.infrastructure.xbrl import statement_processor as sp

    proc = object.__new__(sp.EnhancedFinancialStatementProcessor)
    monkeypatch.setattr(sp.requests, "get", lambda *a, **k: _response(404))
    monkeypatch.setattr(sp.requests, "head", lambda *a, **k: _response(404))
    proc._resolve_optimal_xbrl_url(
        "https://www.sec.gov/Archives/edgar/data/1/000000000124000001/x.htm",
        "0000000001",
        "0000000001-24-000001",
    )
    assert len(acquired) >= 2  # the directory listing, then each HEAD probe


@pytest.mark.parametrize(
    "value,rate", [(None, 8.0), ("", 8.0), (" 3 ", 3.0), ("nope", 8.0), ("0", 8.0)]
)
def test_sec_rate_limit_parsing(monkeypatch, value, rate):
    from gotham.infrastructure.config.settings import sec_rate_limit

    if value is None:
        monkeypatch.delenv("EDGAR_RATE_LIMIT", raising=False)
    else:
        monkeypatch.setenv("EDGAR_RATE_LIMIT", value)
    assert sec_rate_limit() == rate
