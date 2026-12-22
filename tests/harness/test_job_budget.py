"""HAR-6 (D-86): per-job deadline and token/cost budget."""

from __future__ import annotations

import pytest

from gotham.domain.errors import GothamError
from gotham.harness.orchestration import deadline
from gotham.harness.orchestration.deadline import JobBudgetExceededError, job_budget
from gotham.harness.tracing.usage import UsageRecord
from tests.support.fake_llm import ScriptedChatModel, finalize, tool_call
from gotham.harness.tools.schema import tool


def _rec(inp=60, out=60, cost=None):
    return UsageRecord(
        run_id=None,
        agent="a",
        ticker=None,
        step=1,
        model="m",
        input_tokens=inp,
        output_tokens=out,
        cached_tokens=0,
        latency_ms=1.0,
        ok=True,
        cost_usd=cost,
    )


def test_no_budget_means_no_checks():
    assert deadline.current_budget() is None
    deadline.check_budget()  # no-op
    deadline.charge(_rec())  # no-op


def test_deadline(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(deadline.time, "monotonic", lambda: now[0])
    with job_budget(deadline_s=10) as b:
        deadline.check_budget()
        now[0] = 111.0
        with pytest.raises(JobBudgetExceededError, match="job deadline exceeded"):
            deadline.check_budget()
        assert b.remaining_s() == 0
    assert deadline.current_budget() is None


def test_token_and_cost_caps():
    with job_budget(max_tokens=200) as b:
        deadline.charge(_rec())
        deadline.check_budget()
        deadline.charge(_rec())
        assert b.tokens == 240
        with pytest.raises(
            JobBudgetExceededError, match="job budget exceeded: 240 tokens > 200"
        ):
            deadline.check_budget()
    with job_budget(max_cost_usd=0.5, price=lambda r: 0.3):
        deadline.charge(_rec())
        deadline.check_budget()
        deadline.charge(_rec())
        with pytest.raises(JobBudgetExceededError, match=r"\$0.60 > \$0.50"):
            deadline.check_budget()


def test_error_is_a_gotham_error_and_dead_letters():
    from gotham.harness.orchestration.failure_rules import job_is_retryable

    assert issubclass(JobBudgetExceededError, GothamError)
    assert JobBudgetExceededError("x").retryable is False
    assert (
        job_is_retryable("JobBudgetExceededError: job deadline exceeded after 3600s")
        is False
    )
    assert job_is_retryable("job budget exceeded: 9 tokens > 1") is False


@tool
def echo(value: int) -> str:
    """Echo an integer back."""
    return f"echo:{value}"


def test_loop_stops_before_the_call_that_would_exceed(monkeypatch):
    from gotham.harness.loop import filings_loop as fa

    def with_usage(msg):
        msg.usage_metadata = {
            "input_tokens": 150,
            "output_tokens": 10,
            "total_tokens": 160,
        }
        return msg

    llm = ScriptedChatModel(
        [with_usage(tool_call("echo", value=1)), finalize({"a": 1})]
    )
    with job_budget(max_tokens=100):
        with pytest.raises(JobBudgetExceededError):
            fa.run_agent_loop("S", "M", [echo], chat_llm=llm)
    assert llm.call_count == 1


def test_workflow_checks_before_each_step(monkeypatch):
    from gotham.harness.orchestration.workflow import END, ReplaceState, Step, Workflow

    now = [0.0]
    monkeypatch.setattr(deadline.time, "monotonic", lambda: now[0])
    ran = []

    def slow(state):
        ran.append("a")
        now[0] = 50.0
        return state

    def never(state):
        ran.append("b")
        return state

    wf = Workflow(
        "wf",
        [Step("a", slow), Step("b", never)],
        entry="a",
        routes={"a": "b", "b": END},
        state=ReplaceState(),
        app_name="t",
    )
    with job_budget(deadline_s=10):
        with pytest.raises(JobBudgetExceededError):
            wf.invoke({})
    assert ran == ["a"]


def test_worker_job_scope_opens_budget_and_holds_the_queue(monkeypatch):
    from gotham.harness.tracing.usage import current_run_id
    from gotham.interface.workers.base import job_scope

    monkeypatch.setenv("JOB_DEADLINE_S", "120")
    monkeypatch.setenv("JOB_MAX_TOKENS", "5000")
    monkeypatch.setenv("LLM_PRICES", "m=1:1")
    holds = []

    class Q:
        def hold_until(self, value):
            holds.append(value)

    with job_scope(Q(), "run-1"):
        b = deadline.current_budget()
        assert current_run_id() == "run-1"
        assert b.max_tokens == 5000 and 119 < b.remaining_s() <= 120
        deadline.charge(_rec(inp=1_000_000, out=0))
        assert b.cost_usd == pytest.approx(1.0)
        deadline.restart_deadline()
        assert len(holds) == 2 and holds[1] >= holds[0]  # the queue is told too
    assert holds[0] is not None and holds[-1] is None
    assert deadline.current_budget() is None
    monkeypatch.setenv("JOB_DEADLINE_S", "0")
    monkeypatch.delenv("LLM_PRICES")
    with job_scope(object(), "run-2"):
        assert deadline.current_budget().deadline is None


def test_restart_gives_the_next_filing_the_whole_time_and_keeps_the_caps(monkeypatch):
    """D-248: 69 filings of a few minutes each do not share one hour."""
    now = [0.0]
    monkeypatch.setattr(deadline.time, "monotonic", lambda: now[0])
    told = []
    with job_budget(deadline_s=10, max_tokens=200, on_deadline=told.append) as b:
        for _ in range(5):
            now[0] += 8.0
            deadline.check_budget()
            deadline.restart_deadline()
        assert told == [10.0, 18.0, 26.0, 34.0, 42.0, 50.0]
        now[0] += 11.0
        with pytest.raises(JobBudgetExceededError, match="exceeded after 10s"):
            deadline.check_budget()
        deadline.charge(_rec(inp=300, out=0))
        deadline.restart_deadline()
        assert not b.out_of_time() and b.over_cap() == "300 tokens > 200"
        with pytest.raises(JobBudgetExceededError, match="job budget exceeded"):
            deadline.check_budget()


def test_restart_without_a_time_limit_does_nothing():
    deadline.restart_deadline()  # no budget open
    with job_budget(max_tokens=1) as b:
        deadline.restart_deadline()
        assert b.deadline is None and not b.out_of_time()
