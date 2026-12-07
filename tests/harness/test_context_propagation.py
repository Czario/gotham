"""CONC-2 (D-104): progress hooks follow the run into its worker threads.

Hook callbacks live in context variables. Work a run hands to a thread (the
hierarchy step's per-statement pool, the ADK helper thread) runs in a copy
of the submitting context, so its ``report_call``/``report_detail`` reach
the run's callbacks; an unrelated thread still starts with none. Network
retry diagnostics are reported once per log record, not once per loop that
happens to be running.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from gotham.harness.tracing import hooks
from gotham.harness.tracing.context import bind_context


@pytest.fixture
def collected():
    calls: list[str] = []
    details: list[str] = []
    hooks.set_call_callback(calls.append)
    hooks.set_detail_callback(details.append)
    yield calls, details
    hooks.set_call_callback(None)
    hooks.set_detail_callback(None)


def test_bound_work_in_a_pool_reports_to_the_submitting_run(collected):
    calls, details = collected

    def work(n: int) -> int:
        hooks.report_call(f"call {n}")
        hooks.report_detail(f"detail {n}")
        return n

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(bind_context(work), range(6))) == list(range(6))
    assert sorted(calls) == [f"call {n}" for n in range(6)]
    assert sorted(details) == [f"detail {n}" for n in range(6)]


def test_an_unrelated_thread_starts_without_callbacks(collected):
    calls, _ = collected
    seen: list[object] = []

    def other():
        seen.append(hooks.get_call_callback())
        hooks.set_call_callback(lambda m: None)  # stays in this thread

    t = threading.Thread(target=other)
    t.start()
    t.join()
    assert seen == [None]
    hooks.report_call("still mine")
    assert calls == ["still mine"]


def test_a_callback_set_inside_bound_work_does_not_leak_out(collected):
    calls, _ = collected

    def work():
        hooks.set_call_callback(lambda m: None)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(bind_context(work)).result()
    hooks.report_call("after")
    assert calls == ["after"]


def test_hierarchy_statements_in_parallel_report_to_the_run(collected):
    from gotham.application.filings.steps.hierarchy import make_hierarchy_agent_node
    from tests.unit.agent.test_hierarchy_agent_unified import _bundle, _Service

    _, details = collected
    stored = [
        {
            "_id": "r1",
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
            "dimension_concept": False,
        }
    ]
    income = _bundle([{"concept": "us-gaap:Revenues", "label": "Revenues"}])
    balance = _bundle([{"concept": "us-gaap:Revenues", "label": "Revenues"}])
    balance.statement_type = "balance"
    out = make_hierarchy_agent_node(_Service(stored))(
        {"cik": "0000320193", "status": "validated", "bundles": [income, balance]}
    )
    assert out["status"] == "hierarchy_agent_done"
    reported = " ".join(details)
    assert "income" in reported and "balance" in reported


def test_the_adk_helper_thread_runs_in_the_callers_context(collected):
    from gotham.harness.adk_runtime import run_on_adk

    calls, _ = collected

    async def drive(caller):
        hooks.report_call(f"from {threading.current_thread().name}")
        return "ok"

    assert run_on_adk(drive) == "ok"
    assert calls == ["from gotham-adk"]


# ── network diagnostics ──────────────────────────────────────────────────────


def test_nested_loops_report_a_retry_once_and_detach_cleanly(collected):
    from gotham.harness.loop import filings_loop as fl

    calls, _ = collected
    watched = logging.getLogger("httpx")
    before = list(watched.handlers)
    level = watched.level
    watched.setLevel(logging.INFO)
    try:
        with fl._network_diagnostics():
            with fl._network_diagnostics():  # a second loop running meanwhile
                watched.info("Retrying request in 0.5 seconds")
        assert len([c for c in calls if "[network]" in c]) == 1
        assert watched.handlers == before
    finally:
        watched.setLevel(level)
