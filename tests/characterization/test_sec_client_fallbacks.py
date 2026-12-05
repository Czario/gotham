"""Pin fallback and lookup paths in ``ticker_resolver`` and ``SECAPIClient``.

These error-handling branches previously depended on pytest-xdist worker order
(whether ``ticker_resolver._loaded`` was already True from an earlier test).
Testing them directly makes their coverage deterministic.
"""

from __future__ import annotations

from unittest.mock import patch

import gotham.infrastructure.sec.ticker_resolver as ticker_resolver
from gotham.infrastructure.sec.submissions import SECAPIClient


def test_ticker_resolver_handles_sec_api_error(monkeypatch) -> None:
    monkeypatch.setattr(ticker_resolver, "_loaded", False)
    monkeypatch.setattr(ticker_resolver, "_ticker_to_cik", {})
    monkeypatch.setattr(ticker_resolver, "_cik_to_ticker", {})
    monkeypatch.setattr(ticker_resolver, "_cik_to_name", {})

    with patch.object(
        ticker_resolver.requests, "get", side_effect=RuntimeError("offline")
    ):
        result = ticker_resolver.get_cik_to_ticker()

    assert result == {}


def test_sec_client_handles_ticker_loader_error_and_normalizes_cik() -> None:
    with patch(
        "gotham.infrastructure.sec.ticker_resolver.get_cik_to_ticker",
        side_effect=RuntimeError("boom"),
    ):
        client = SECAPIClient()

    assert client.cik_to_ticker == {}

    client.cik_to_ticker = {"320193": "AAPL"}
    assert client.get_ticker_from_cik("0000320193") == "AAPL"
    assert client.get_ticker_from_cik("9999999999") is None
