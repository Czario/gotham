"""The admin panel gets plain sentences, not the CLI's terminal shorthand."""

from __future__ import annotations

import pytest

from gotham.interface.workers.progress_text import note_text, step_text
from gotham.interface.workers.xbrl_worker import _saved_text, _start_text


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        ("0001321655 fetching filings...", "Fetching the filing list from SEC EDGAR"),
        ("PLTR   0/1 filings", "Found 1 filing to process"),
        ("PLTR   0/3 filings", "Found 3 filings to process"),
        ("downloading / parsing XBRL", "Downloading and parsing XBRL data"),
        ("extracting  income", "Extracting income statement"),
        ("extracting  balancesheet", "Extracting balance sheet"),
        ("extracting  cashflow", "Extracting cash flow statement"),
        ("running filing agent...", "Validating and mapping statements"),
        ("income: fast-path", "Income statement: matches the stored line items"),
        ("income: running agent...", "Income statement: mapping new line items"),
        ("cashflow: done", "Cash flow statement: line items mapped"),
        ("PLTR   1✓ / 1", "1 of 1 filing done: 1 saved"),
        ("PLTR   0✓ 1❌ / 1", "1 of 1 filing done: 0 saved, 1 failed"),
        ("PLTR   2✓ 1⏭ / 3", "3 of 3 filings done: 2 saved, 1 already stored"),
        ("PLTR   0✓ 1⏭ / 25", "1 of 25 filings done: 0 saved, 1 already stored"),
        (
            "PLTR   filing 2/25  FY2026 Q1  10-Q  0001321655-26-000028",
            "Filing 2 of 25: FY2026 Q1 10-Q (0001321655-26-000028)",
        ),
        (
            "PLTR   filing 4/25  FY?  10-K  0001321655-21-000003",
            "Filing 4 of 25: 10-K (0001321655-21-000003)",
        ),
        ("⚠ connection timeout...", "The AI service timed out: retrying"),
        ("⚠ retrying API connection...", "The AI service did not respond: retrying"),
        ("parsing XBRL  10-Q", "Parsing XBRL data (10-Q)"),
        ("company stage", "Updating company-level data"),
        ("PLTR   company stage...", "Updating company-level data"),
        ("PLTR   no new filings", "No new filing was saved"),
        ("something else...", "Something else"),
    ],
)
def test_step_lines_read_as_sentences(raw, text):
    assert step_text(raw) == text


def test_company_count_line_is_left_out():
    assert step_text("Processing 1 companies...") is None


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (
            "[replace]  deleted 77 existing rows  (latest 10-Q 0001321655-26-000048)",
            "Replaced stored data for 10-Q 0001321655-26-000048: "
            "removed 77 values before writing",
        ),
        (
            "[replace]  deleted 21 existing rows  (FY2026 Q1 [cashflow])",
            "Replaced stored data for FY2026 Q1, cash flow statement: "
            "removed 21 values before writing",
        ),
        (
            "[replace]  no existing rows to delete  (latest 10-Q 0001-26-1)",
            "No stored data to replace for 10-Q 0001-26-1",
        ),
        (
            "[skip]   FY2026 Q3    0001321655-26-000048  already stored",
            "Skipped FY2026 Q3 (0001321655-26-000048): already stored",
        ),
        ("[xbrl]  something odd", "Something odd"),
        ("\nProcessing 25 companies...\n", None),
        (
            "  [xbrl]  FY2026 Q2     10-Q 0001321655-26-000038 0 statement(s) "
            "extracted for statement 'cashflow'",
            "No cash flow statement found in FY2026 Q2 10-Q (0001321655-26-000038)",
        ),
        (
            "  [skip]  period 2026-09-30 already stored  (latest: 2026-09-30)",
            "Skipped the period ending 2026-09-30: already stored",
        ),
        (
            "  [filing] FY2026 Q2     10-Q 0001321655-26-000038 extracting",
            "Extracting FY2026 Q2 10-Q (0001321655-26-000038)",
        ),
        (
            "  [result]  ✗ failed  0001321655-26-000038",
            "Filing 0001321655-26-000038 could not be loaded",
        ),
        (
            "  ⚠️  PLTR (0001321655) completed with errors",
            "PLTR finished, but some filings could not be loaded",
        ),
        (
            "  ❌ CIK 0001321655 failed: timeout",
            "Loading CIK 0001321655 failed: timeout",
        ),
    ],
)
def test_note_lines_read_as_sentences(raw, text):
    assert note_text(raw) == text


def test_start_line():
    assert (
        _start_text("10-K/10-Q", "Palantir Technologies Inc.", "latest")
        == "Loading the latest 10-K/10-Q filing for Palantir Technologies Inc."
    )


@pytest.mark.parametrize(
    ("label", "report_date", "text"),
    [
        ("FY2026 Q3", None, "✓ Saved FY2026 Q3 (10-Q) in 19.9s"),
        ("FY 2026 Q3", None, "✓ Saved FY2026 Q3 (10-Q) in 19.9s"),
        ("FY?", "2026-09-30", "✓ Saved the period ending 2026-09-30 (10-Q) in 19.9s"),
        (None, None, "✓ Saved 10-Q in 19.9s"),
    ],
)
def test_saved_line_never_shows_a_question_mark(label, report_date, text):
    assert _saved_text(label, report_date, "10-Q", "19.9s") == text


# ── 8-K / earnings worker ───────────────────────────────────────────────────

from gotham.interface.workers.progress_text import (  # noqa: E402
    earnings_line_text,
    earnings_node_text,
)


@pytest.mark.parametrize(
    ("node", "text"),
    [
        ("detect_period_node", "Detecting the reporting period"),
        ("agent_document_pipeline_node", "Extracting metrics from the document"),
        ("some_new_step_node", "Some new step"),
    ],
)
def test_earnings_node_starts_read_as_sentences(node, text):
    assert earnings_node_text(node) == text


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (
            "  [load concepts]  71 concepts  (quarterly)",
            "Loaded 71 stored line items (quarterly)",
        ),
        ("  [detect type]    pdf", "Document type: PDF"),
        (
            "  [period]         ✓  quarterly  FY2026 Q3",
            "Reporting period: FY2026 Q3 (quarterly)",
        ),
        (
            "  [check period]   re-extract FY2026 Q3 — replace after successful save",
            "FY2026 Q3 is already stored: it will be replaced once the new data is saved",
        ),
        (
            "  [check period]   new period — proceeding",
            "New reporting period: nothing stored to replace",
        ),
        ("  [agent pipe]  → 42 metrics extracted", "Extracted 42 metrics"),
        (
            "  [agent pipe]  concepts: 60 mapped  5 derived  6 not in filing  (of 71)",
            "Line items: 60 mapped, 5 derived, 6 not in the filing (of 71)",
        ),
        ("  [save]  ✗ upsert failed: boom", "Save error: upsert failed: boom"),
        ("  [load concepts]  ✗ skipped — no concepts", "Line items error: no concepts"),
        (
            "  [q4]  skipped — no CIK / no saved concepts",
            "Q4 skipped: no CIK / no saved concepts",
        ),
        ("  [detect type]    failed — bad bytes", "Document type error: bad bytes"),
        (
            "  [memory]  2 learning(s) committed after save",
            "Learning: 2 learning(s) committed after save",
        ),
        ("  [industry]  tracked 3 KPIs", "Industry: tracked 3 KPIs"),
        ("plain text line", "Plain text line"),
    ],
)
def test_earnings_lines_read_as_sentences(raw, text):
    assert earnings_line_text(raw) == text


@pytest.mark.parametrize(
    ("counts", "text"),
    [
        (
            {"processed": 1, "skipped": 1, "failed": 1, "total_filings": 3},
            "✓ Loaded all filings in 1m 04s: 1 saved, 1 already stored, 1 not loaded",
        ),
        (
            {"processed": 5, "skipped": 0, "failed": 0, "total_filings": 5},
            "✓ Loaded all filings in 1m 04s: 5 saved",
        ),
        (
            {"processed": 0, "skipped": 25, "failed": 0, "total_filings": 25},
            "✓ Already up to date: all 25 filings are stored (1m 04s)",
        ),
    ],
)
def test_full_load_summary(counts, text):
    from gotham.interface.workers.xbrl_worker import _full_load_text

    assert _full_load_text(counts, "1m 04s") == text


def test_fill_revised_names_each_filing():
    """``--fill-revised`` shows which filing it is re-checking."""
    from types import SimpleNamespace

    from gotham.application.normalization.revisions.backfill import _report_filing

    lines = []
    progress = SimpleNamespace(set_status=lines.append)
    app = SimpleNamespace(
        progress=progress, _format_filing_period=lambda f, c: "FY2024 Q1"
    )
    filing = {"accessionNumber": "0001321655-24-000071"}
    _report_filing(app, "PLTR", 3, 25, filing, {}, "10-Q")
    assert lines == ["PLTR   revisions 3/25  FY2024 Q1  10-Q  0001321655-24-000071"]
