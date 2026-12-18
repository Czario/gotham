"""8-K/6-K dispatch of the main CLI, and the scraper app's small methods."""

from __future__ import annotations

import argparse
from types import SimpleNamespace
from typing import Any

import pytest

from gotham.domain.forms import canonicalize_statement_type
from gotham.interface.cli import cli_earnings
from gotham.interface.cli.scraper_app import SECDataScraperApp


def _args(**over: Any) -> argparse.Namespace:
    base: dict[str, Any] = dict(
        companies=None, file=None, statement=None, fiscal_quarter=None, url=None,
        pdf=None, latest=False, earnings=False, end_year=None, fiscal_year=None,
        upsert=False, replace=False, accession=None, year=2010, guidance_only=False,
        dry_run=False, verbose=False, debug=False, quarterly_only=False,
    )  # fmt: skip
    return argparse.Namespace(**{**base, **over})


def test_company_tokens_come_from_the_flags_and_the_file(tmp_path):
    path = tmp_path / "companies.txt"
    path.write_text("AAPL, MSFT  # large caps\n\n# nothing here\n0000320193\n")
    tokens = cli_earnings._collect_company_tokens(
        _args(companies=["NVDA", " "], file=str(path))
    )
    assert tokens == ["NVDA", "AAPL", "MSFT", "0000320193"]


def test_a_missing_companies_file_stops_the_run(tmp_path, capsys):
    with pytest.raises(SystemExit):
        cli_earnings._collect_company_tokens(_args(file=str(tmp_path / "none.txt")))
    assert "Companies file not found" in capsys.readouterr().out


def test_earnings_mode_needs_a_company(capsys):
    with pytest.raises(SystemExit):
        cli_earnings._dispatch_earnings_cli(_args(), [])
    assert "requires --companies" in capsys.readouterr().out


def test_a_url_runs_one_live_earnings_job(monkeypatch):
    seen: list[list[str]] = []
    monkeypatch.setattr("gotham.interface.cli.earnings.main", seen.append)
    stmt = ",".join(canonicalize_statement_type(s) for s in ("income", "cashflow"))
    cli_earnings._dispatch_earnings_cli(
        _args(
            url="https://x/ex99.htm", accession=["0001-26-1"], quarterly_only=True,
            guidance_only=True, upsert=True, statement="income,cashflow",
            dry_run=True, verbose=True,
        ),
        [],
        override_tokens=["aapl", "320193"],
    )  # fmt: skip
    assert seen == [
        [
            "--ticker", "AAPL", "--cik", "0000320193", "--form", "8-K",
            "--filing-url", "https://x/ex99.htm", "--accession", "0001-26-1",
            "--quarterly-only", "--guidance-only", "--upsert",
            "--statements", stmt, "--dry-run", "-v",
        ]
    ]  # fmt: skip


def test_a_year_range_runs_the_backfill(monkeypatch):
    seen: list[list[str]] = []
    monkeypatch.setattr("gotham.interface.cli.earnings_backfill.main", seen.append)
    cli_earnings._dispatch_earnings_cli(
        _args(
            year=2015, end_year=2020, fiscal_quarter="Q2", replace=True,
            guidance_only=True, dry_run=True, debug=True, accession=["a", "b"],
        ),
        ["--year", "2015"],
        override_tokens=["aapl"],
        earnings_forms=["6-K"],
    )  # fmt: skip
    (argv,) = seen
    assert argv[:4] == ["--ticker", "AAPL", "--form", "6-K"]
    for flag, value in (
        ("--from-year", "2015"), ("--to-year", "2020"), ("--fiscal-quarter", "2"),
    ):  # fmt: skip
        assert argv[argv.index(flag) + 1] == value
    assert argv[argv.index("--accession") + 1 :][:2] == ["a", "b"]
    assert {"--replace", "--guidance-only", "--dry-run", "-v"} <= set(argv)


def test_a_backfill_does_not_mix_tickers_and_ciks(monkeypatch, capsys):
    monkeypatch.setattr("gotham.interface.cli.earnings_backfill.main", lambda a: None)
    with pytest.raises(SystemExit):
        cli_earnings._dispatch_earnings_cli(
            _args(), [], override_tokens=["aapl", "320193"]
        )
    assert "not mixed" in capsys.readouterr().out


def test_the_run_mode_label_joins_the_flags():
    assert cli_earnings._run_mode_label(_args()) == "default"
    label = cli_earnings._run_mode_label(
        _args(guidance_only=True, upsert=True, latest=True)
    )
    assert label == "guidance_only+upsert+latest"


def test_no_database_means_no_report_db(monkeypatch):
    def down() -> Any:
        raise RuntimeError("no mongo")

    monkeypatch.setattr("gotham.infrastructure.storage.mongo.client.get_database", down)
    assert cli_earnings._safe_get_report_db() is None


# ── the scraper app, built without connecting to anything ───────────────────


def _app() -> SECDataScraperApp:
    app = SECDataScraperApp.__new__(SECDataScraperApp)
    app._ensure_audit = lambda: None  # type: ignore[method-assign]
    return app


def test_the_filing_index_url_drops_the_dashes_from_the_folder():
    assert _app()._build_sec_url("320193", "0000320193-26-000001") == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019326000001/"
        "0000320193-26-000001-index.htm"
    )


def test_an_annual_load_needs_all_three_statements():
    full = [("income", {}), ("balance_sheet", {}), ("cash-flow", {})]
    assert SECDataScraperApp._has_complete_annual_statement_set(full)
    assert not SECDataScraperApp._has_complete_annual_statement_set(full[:2])
    assert _app().setup_database() is True


def test_the_session_ledger_is_best_effort():
    app, recorded = _app(), []
    app._agent_session = None
    app._record_filing_session("1", "A-1", "saved")  # no session: nothing happens
    app._agent_session = SimpleNamespace(record_filing=lambda **kw: recorded.append(kw))
    app._record_filing_session("1", "A-1", "saved", elapsed_s=1.5)
    assert recorded == [
        {"cik": "1", "accession_number": "A-1", "status": "saved", "elapsed_s": 1.5}
    ]

    def broken(**kw: Any) -> None:
        raise RuntimeError("ledger down")

    app._agent_session = SimpleNamespace(record_filing=broken)
    app._record_filing_session("1", "A-2", "failed")  # swallowed


def test_a_new_job_starts_with_empty_caches():
    app, reset = _app(), []
    app._norm_service = SimpleNamespace(reset_caches=lambda: reset.append(1))
    app._fye_cache, app._fy_convention_cache = {"a": 1}, {"b": 2}
    app.reset_job_caches()
    assert reset == [1] and app._fye_cache == {} and app._fy_convention_cache == {}


def test_cleanup_closes_the_database_and_never_raises():
    app, closed = _app(), []
    app.db_config = SimpleNamespace(disconnect=lambda: closed.append(1))
    app.cleanup()

    def broken() -> None:
        raise RuntimeError("already closed")

    app.db_config = SimpleNamespace(disconnect=broken)
    app.cleanup()
    assert closed == [1]
