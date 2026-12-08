"""A normal load ends with the revised-value pass (D-150)."""

from __future__ import annotations

import pytest

from gotham.interface.cli import cli_runs
from gotham.interface.cli.cli_args import build_main_parser


def _run(monkeypatch, argv):
    calls = []
    monkeypatch.setattr(
        "gotham.application.normalization.revisions.backfill."
        "backfill_revised_values_for_company",
        lambda app, cik, ticker="": calls.append((cik, ticker)) or {"revised_count": 2},
    )
    args = build_main_parser().parse_args(argv)
    cli_runs.collect_revised_after_load(args, object(), "0000320193", "AAPL")
    return calls


def test_a_normal_load_collects_revised_values(monkeypatch):
    assert _run(monkeypatch, ["--companies", "AAPL"]) == [("0000320193", "AAPL")]


@pytest.mark.parametrize(
    "extra",
    [
        ["--no-revised"],
        ["--latest"],
        ["--fiscal-year", "2024"],
        ["--fiscal-year", "2024", "--quarter", "Q2"],
        ["--dry-run"],
        ["--guidance-only"],
    ],
)
def test_the_pass_is_skipped_when_it_cannot_add_anything(monkeypatch, extra):
    assert _run(monkeypatch, ["--companies", "AAPL", *extra]) == []


def test_a_mixed_forms_load_collects_revised_values(monkeypatch):
    """``--form 20f-6k`` and ``--form 8k-10k-10q`` load through cli_mixed."""
    from gotham.interface.cli import cli_mixed

    calls = []

    class App:
        def setup_database(self):
            return True

        def process_multiple_companies(self, ciks, resume=True):
            calls.append(("load", ciks[0]))
            return {ciks[0]: {"success": True, "failed": 0}}

        def cleanup(self):
            calls.append(("cleanup",))

    monkeypatch.setattr(cli_mixed, "build_scraper_app", lambda *a, **k: App())
    monkeypatch.setattr(
        cli_mixed,
        "collect_revised_after_load",
        lambda args, app, cik, ticker: calls.append(("revised", cik, ticker)),
    )
    args = build_main_parser().parse_args(["--companies", "TSM", "--form", "20f-6k"])
    cli_mixed.load_xbrl_forms(args, "0001046179", "TSM", ["20-F"])
    assert calls == [
        ("load", "0001046179"),
        ("revised", "0001046179", "TSM"),
        ("cleanup",),
    ]
