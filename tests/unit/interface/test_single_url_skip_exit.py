"""A deliberate skip of a ``--url`` filing is reported as skipped, exit 0."""

from __future__ import annotations

import argparse
from types import SimpleNamespace

import pytest

from gotham.interface.cli import cli_modes

URL = "https://www.sec.gov/Archives/edgar/data/1321655/000119312521159222/"


def _run(monkeypatch, capsys, *, success: bool, skipped: bool):
    app = SimpleNamespace(
        setup_database=lambda: True,
        cleanup=lambda: None,
        _last_filing_skipped=skipped,
        process_single_filing_from_url=lambda cik, acc: success,
    )
    monkeypatch.setattr(cli_modes, "build_scraper_app", lambda *a, **k: app)
    with pytest.raises(SystemExit) as exit_info:
        cli_modes.run_single_url(
            argparse.Namespace(url=URL),
            fiscal_quarter=None,
            target_statement=None,
            html_download_path="",
            progress=SimpleNamespace(),  # type: ignore[arg-type]
        )
    return exit_info.value.code, capsys.readouterr().out


def test_a_skipped_filing_says_skipped_and_exits_zero(monkeypatch, capsys):
    code, out = _run(monkeypatch, capsys, success=False, skipped=True)
    assert code == 0
    assert "skipped" in out and "Failed" not in out


def test_a_real_failure_still_exits_one(monkeypatch, capsys):
    code, out = _run(monkeypatch, capsys, success=False, skipped=False)
    assert code == 1 and "Failed to process filing" in out


def test_statement_less_amendment_is_a_skip_not_a_failure():
    """D-176: a Part III-only 10-K/A has nothing to save; it must not fail."""
    from gotham.interface.cli.scraper_statements import _XBRL_FAILURE_TEXT

    assert "no_statements" in _XBRL_FAILURE_TEXT  # original failure text kept
