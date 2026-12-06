"""OBS-3 (D-82): ``earnings-failures`` reports failed runs from pipeline_runs."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from gotham.interface.cli import earnings_failures as cli


class _Store:
    def __init__(self, docs):
        self.docs, self.queries = docs, []

    def find(self, query):
        self.queries.append(query)
        return list(self.docs)


def _doc(ticker, outcome, error, attempts=1):
    return {
        "ticker": ticker,
        "pipeline": "earnings",
        "outcome": outcome,
        "error": error,
        "attempts": attempts,
        "ended": datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc),
    }


def test_default_query_is_failed_earnings_runs():
    q = cli._build_query(cli._parse_args([]))
    assert q == {
        "pipeline": "earnings",
        "outcome": {"$in": ["retrying", "dead_lettered", "rejected"]},
    }


def test_query_filters():
    q = cli._build_query(
        cli._parse_args(
            [
                "--ticker",
                "msft",
                "aapl",
                "--status",
                "dead_lettered",
                "--days",
                "3",
                "--pipeline",
                "all",
            ]
        )
    )
    assert q["outcome"] == "dead_lettered" and "pipeline" not in q
    assert q["ticker"] == {"$in": ["MSFT", "AAPL"]}
    assert set(q["ended"]) == {"$gte"}
    assert cli._build_query(cli._parse_args(["--ticker", "msft"]))["ticker"] == "MSFT"


def test_error_kind():
    assert cli._error_kind(
        "AgentContextOverflowError: LLM context window exceeded"
    ) == ("AgentContextOverflowError")
    assert (
        cli._error_kind("invalid temporary_filing_id: x")
        == "invalid temporary_filing_id"
    )
    assert cli._error_kind(None) == "unknown"


def test_report_lists_runs_and_totals(capsys):
    store = _Store(
        [
            _doc("MSFT", "dead_lettered", "AgentContextOverflowError: too long", 2),
            _doc("AAPL", "retrying", "ProviderError: 503"),
            _doc("AAPL", "dead_lettered", "AgentContextOverflowError: too long", 2),
        ]
    )
    cli.main([], store=store)
    out = capsys.readouterr().out
    assert "Failed runs (3)" in out and "MSFT" in out and "dead_lettered" in out
    assert "AgentContextOverflowError" in out and "2026-12-01 09:30" in out
    assert store.queries[0]["pipeline"] == "earnings"


def test_report_when_nothing_failed(capsys):
    cli.main(["--detail"], store=_Store([]))
    assert "No failed runs found" in capsys.readouterr().out


def test_storage_error_exits_1(capsys):
    class _Broken:
        def find(self, query):
            raise RuntimeError("mongo down")

    with pytest.raises(SystemExit) as info:
        cli.main([], store=_Broken())
    assert info.value.code == 1 and "mongo down" in capsys.readouterr().out
