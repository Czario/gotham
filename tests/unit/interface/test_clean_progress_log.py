"""Progress logs keep milestones; per-call agent chatter stays off the log (D-158).

Each LLM call, tool call and timing line only updates the live status (the
CLI's status line, the UI's job header). Warnings and errors always show.
"""

from __future__ import annotations

import pytest

from gotham.harness.tracing.hooks import is_chatter


@pytest.mark.parametrize(
    "msg",
    [
        "calling deepseek...",
        "tool: read_lines",
        "finalizing...",
        "  [llm]  agent step 3  → calling llm  (deepseek)",
        "  [llm]  chunk 1/1  → calling llm  (deepseek)",
        "  [timing]  llm step 3 took 2.1s  (deepseek)",
        "  [tool]  step 4 → read_lines(start=1, end=40)",
        "  [tool]  step 9 → submit_metrics()",
    ],
)
def test_per_call_lines_are_chatter(msg):
    assert is_chatter(msg)


# Internal detail of an earnings run: shown in the job header / verbose
# CLI, not in the log (D-160). Each is followed by a result line that stays.
@pytest.mark.parametrize(
    "msg",
    [
        "  [http]  GET https://www.sec.gov/Archives/edgar/data/1/0001/ex991.htm",
        "  [http]  PDF download  https://ir.example.com/q3.pdf",
        "  [db]  query normalized_concepts_quarterly  concepts for CIK 0001792789",
        "  [db]  query concept_values_quarterly  calculated concepts for CIK 1",
        "  [agent doc]  59,042 chars, 1,438 lines → agent",
        "  [pipeline]  🧠 AGENT extraction  (deepseek)",
        "  [prescan]  statements likely in Exhibit EX-99.1 (lines 1-1438)",
        "  [prescan]  strong statement signal (income) — skipping LLM indexer",
        "  [prescan]  financial statements section extracted — 5,983 chars",
        "  [industry]  context injected — SIC 7389 (Services-Business Services)",
        "  [period]  agent period detection (DASH)",
        "  [check]  new period — Three Months Ended September 30, 2026 (FY2026 Q3)",
        "  [load concepts]  loaded 148/164 concept(s) (quarterly) [income]",
        "  [save]  upserting 48 mapped + 37 derived concept(s) for CIK 1",
        "  [save]  replace: upserting 48 mapped + 37 derived concept(s)",
        "  [fetch]  Exhibit EX-99.1 — EX-99.1: 58,747 chars → lines 1-1438",
        "  [guidance]  6 guidance record(s) extracted for DASH",
    ],
)
def test_earnings_internal_detail_is_chatter(msg):
    assert is_chatter(msg)


@pytest.mark.parametrize(
    "msg",
    [
        "income: running agent...",
        "balancesheet: done",
        "extracting statements from HTML...",
        "  [llm]  ✗ provider error at step 2: 402 Insufficient Balance",
        "  [tool]  ⚠ submit_metrics rejected by verifier: missing revenue",
        "  [network]  ⚠ API connection issue, retrying",
        "  [auto-q4]  ✓ FY2025 Q4 calculated (12 values)",
        # earnings results that stay in the log
        "  [fetch]  59,042 chars, 1,438 lines (1 exhibit(s))",
        "  [period]  ✓ quarterly  FY2026  Three Months Ended September 30, 2026",
        "  [db]  ✓ upserted 85 concept(s) → concept_values_quarterly  FY2026 Q3",
        "  [guidance]  ✓ upserted 6/6 guidance record(s) for DASH",
        "  [q4]  skipped — FY2026 Q3 is not annual",
        "  [check]  skipped — period already loaded",
        "  [pipeline]  deaccumulate: beginning cash for Q3 from Q2",
        "  [pipeline]  ⚠ currency: EUR values omitted",
        "  [save]  ⚠ omitted 2 value(s) with mismatched currency",
        "  [period]  ✗ DASH not in normalize_data — cannot anchor",
        "",
    ],
)
def test_milestones_warnings_and_errors_are_not_chatter(msg):
    assert not is_chatter(msg)


class Pub:
    def __init__(self):
        self.sent = []

    def publish(self, node, message, *args, kind=None, **kw):
        self.sent.append((message, kind))


def test_xbrl_worker_publishes_chatter_as_transient_status():
    from gotham.interface.workers.xbrl_worker import WorkerProgressManager

    pub = Pub()
    pm = WorkerProgressManager(pub, "AAPL")
    for msg in [
        "income: running agent...",
        "calling deepseek...",
        "tool: read_lines",
        "tool: read_lines",
        "income: done",
        "income: done",
    ]:
        pm.set_status(msg)
    assert pub.sent == [
        ("► income: running agent...", "step_start"),
        ("calling deepseek...", "status"),
        ("tool: read_lines", "status"),
        ("tool: read_lines", "status"),
        ("► income: done", "step_start"),
    ]


def test_earnings_worker_publishes_chatter_as_status_and_still_counts_llm_calls():
    from gotham.interface.workers.earnings_progress import make_call_callback

    pub = Pub()
    count = [0]
    cb = make_call_callback(pub, "AAPL", count)
    cb("  [llm]  agent step 1  → calling llm  (deepseek)")
    cb("  [tool]  step 1 → read_lines(start=1)")
    cb("  [llm]  ✗ provider error at step 2: boom")
    assert count[0] == 1
    assert [k for _, k in pub.sent] == ["status", "status", "call"]


def _filings_presenter(detailed):
    from gotham.interface.cli.filings_presenter import StepPresenter

    lines: list[str] = []
    return StepPresenter(writer=lines.append, detailed=detailed), lines


def test_cli_hides_chatter_unless_detailed():
    quiet, quiet_lines = _filings_presenter(False)
    loud, loud_lines = _filings_presenter(True)
    for p in (quiet, loud):
        p.call_callback("  [tool]  step 4 → read_lines(start=1)")
        p.call_callback("  [auto-q4]  ✓ FY2025 Q4 calculated")
    assert quiet_lines == ["  [auto-q4]  ✓ FY2025 Q4 calculated"]
    assert len(loud_lines) == 2


def test_earnings_cli_hides_chatter_but_counts_llm_calls(capsys):
    from gotham.interface.cli.earnings_ui import RunPresenter

    p = RunPresenter("AAPL")
    p.verbose = False
    p.call_cb("  [llm]  agent step 1  → calling llm  (deepseek)")
    p.call_cb("  [timing]  llm step 1 took 2.0s")
    p.call_cb("  [llm]  ✗ provider error at step 2: boom")
    out = capsys.readouterr().out
    assert p.llm_calls == 1
    assert "calling llm" not in out and "took 2.0s" not in out
    assert "provider error" in out


def test_earnings_worker_log_keeps_only_results_for_a_real_run():
    """The call lines of a recorded DASH 8-K run (D-160)."""
    from gotham.interface.workers.earnings_progress import make_call_callback

    run = [
        "  [http]  GET https://www.sec.gov/Archives/edgar/data/1792789/x/ex991.htm",
        "  [fetch]  Exhibit EX-99.1 — EX-99.1: 58,747 chars → lines 1-1438",
        "  [fetch]  59,042 chars, 1,438 lines (1 exhibit(s))",
        "  [period]  agent period detection (DASH)",
        "  [period]  ✓ quarterly  FY2026  Three Months Ended September 30, 2026",
        "  [check]  new period — Three Months Ended September 30, 2026 (FY2026 Q3)",
        "  [db]  query normalized_concepts_quarterly  concepts for CIK 0001792789",
        "  [load concepts]  loaded 148/164 concept(s) (quarterly) [income]",
        "  [pipeline]  🧠 AGENT extraction  (deepseek)",
        "  [agent doc]  59,042 chars, 1,438 lines → agent",
        "  [prescan]  statements likely in Exhibit EX-99.1 — EX-99.1",
        "  [prescan]  strong statement signal (income) — skipping LLM indexer",
        "  [prescan]  financial statements section extracted — 5,983 chars",
        "  [industry]  context injected — SIC 7389 (Services-Business Services, NEC)",
        "  [guidance]  6 guidance record(s) extracted for DASH",
        "  [save]  upserting 48 mapped + 37 derived concept(s) for CIK 0001792789",
        "  [db]  ✓ upserted 85 concept(s) → concept_values_quarterly  FY2026 Q3",
        "  [guidance]  ✓ upserted 6/6 guidance record(s) for DASH",
        "  [q4]  skipped — FY2026 Q3 is not annual; Q4 derives from annual filings only",
    ]
    pub = Pub()
    cb = make_call_callback(pub, "DASH", [0])
    for line in run:
        cb(line)
    logged = [m for m, k in pub.sent if k != "status"]
    assert logged == [
        "[fetch]  59,042 chars, 1,438 lines (1 exhibit(s))",
        "[period]  ✓ quarterly  FY2026  Three Months Ended September 30, 2026",
        "[db]  ✓ upserted 85 concept(s) → concept_values_quarterly  FY2026 Q3",
        "[guidance]  ✓ upserted 6/6 guidance record(s) for DASH",
        "[q4]  skipped — FY2026 Q3 is not annual; Q4 derives from annual filings only",
    ]
