"""A load records revised values as it goes; there is no after-load pass.

Filings load oldest first (``_sort_filings_oldest_first``), so a later
filing's comparative columns find the earlier years already stored and the
load itself records the revisions. Re-checking stored filings is
``--fill-revised``.
"""

from __future__ import annotations

from gotham.interface.cli.cli_args import build_main_parser


def test_a_mixed_forms_load_runs_no_revision_pass(monkeypatch):
    """``--form 20f-6k`` and ``--form 8k-10k-10q`` load through cli_mixed."""
    from gotham.application.normalization.revisions import backfill
    from gotham.interface.cli import cli_mixed

    calls = []

    class App:
        def setup_database(self):
            return True

        def process_multiple_companies(self, ciks, resume=True):
            calls.append(("load", ciks[0]))
            return {ciks[0]: {"success": True, "processed": 3, "failed": 0}}

        def cleanup(self):
            calls.append(("cleanup",))

    monkeypatch.setattr(cli_mixed, "build_scraper_app", lambda *a, **k: App())
    monkeypatch.setattr(
        backfill,
        "backfill_revised_values_for_company",
        lambda *a, **k: calls.append(("revision pass",)),
    )
    args = build_main_parser().parse_args(["--companies", "TSM", "--form", "20f-6k"])
    cli_mixed.load_xbrl_forms(args, "0001046179", "TSM", ["20-F"])
    assert calls == [("load", "0001046179"), ("cleanup",)]


def test_the_cli_has_no_after_load_pass():
    from gotham.interface.cli import cli_runs

    assert not hasattr(cli_runs, "collect_revised_after_load")
