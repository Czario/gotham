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
        "[industry]  context injected",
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
