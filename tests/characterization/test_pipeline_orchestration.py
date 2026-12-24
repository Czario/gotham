"""Characterization: how the three pipelines run their steps (C8).

Recorded against LangGraph (earnings) and the home-grown runner (filings,
company) before both were replaced by the ADK workflow engine, through the
public builders with the step functions swapped for recorders:

- earnings (LangGraph): input and updates are filtered to the declared state
  keys (KB-4), partial updates merge, values are passed by reference;
- filings / company: the step's return value REPLACES the state (dropped keys
  are gone), every input key is kept;
- every step is wrapped by ``with_hooks``: an exception becomes
  ``status="failed"`` (which ends the run), ``KeyboardInterrupt`` propagates,
  and a ``None`` / non-dict return fails inside the wrapper (AttributeError);
- routing: "next step, or end on failed/skipped" chains; the company chain
  always runs every step; steps run on the caller's thread.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Callable

import pytest

Update = Callable[[dict], Any]


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.threads: set[int] = set()

    def node(self, name: str, update: Update | None = None) -> Callable[[dict], Any]:
        def fn(state: dict) -> Any:
            self.calls.append((name, dict(state)))
            self.threads.add(threading.get_ident())
            return update(state) if update else {**state}

        fn.__name__ = f"{name}_node"
        return fn

    @property
    def order(self) -> list[str]:
        return [n for n, _ in self.calls]

    def seen(self, name: str) -> dict:
        return next(s for n, s in self.calls if n == name)


# ── earnings (LangGraph today) ───────────────────────────────────────────────

EARNINGS_NODES = [
    "fetch_filing",
    "detect_period",
    "check_period",
    "load_company_concepts",
    "agent_document_pipeline",
    "mongodb_save",
    "save_guidance",
    "calculate_q4",
]


def _earnings(
    monkeypatch, updates: dict[str, Update] | None = None, guidance_only=False
):
    from gotham.application.earnings import pipeline

    rec = Recorder()
    updates = updates or {}
    names = (
        ["fetch_filing", "detect_period", "extract_guidance_only", "save_guidance"]
        if guidance_only
        else EARNINGS_NODES
    )
    for name in names:
        monkeypatch.setattr(pipeline, f"{name}_node", rec.node(name, updates.get(name)))
    graph = (
        pipeline.build_guidance_only_graph()
        if guidance_only
        else pipeline.build_graph()
    )
    return graph, rec


def _status(value):
    return lambda s: {"status": value}


def test_earnings_happy_path_runs_every_step_in_order(monkeypatch):
    graph, rec = _earnings(monkeypatch, {"mongodb_save": _status("saved")})
    out = graph.invoke({"ticker": "ACME", "status": "start"})
    assert rec.order == EARNINGS_NODES
    assert out == {"ticker": "ACME", "status": "saved"}
    assert rec.threads == {threading.get_ident()}


@pytest.mark.parametrize("stop_at", EARNINGS_NODES[:5])
@pytest.mark.parametrize("status", ["failed", "skipped"])
def test_earnings_failed_or_skipped_ends_the_run(monkeypatch, stop_at, status):
    graph, rec = _earnings(monkeypatch, {stop_at: _status(status)})
    out = graph.invoke({"ticker": "ACME"})
    assert rec.order == EARNINGS_NODES[: EARNINGS_NODES.index(stop_at) + 1]
    assert out["status"] == status


@pytest.mark.parametrize("status", ["extracted", "failed", "blocked", None])
def test_earnings_post_save_steps_need_a_save(monkeypatch, status):
    graph, rec = _earnings(monkeypatch, {"mongodb_save": _status(status)})
    graph.invoke({"ticker": "ACME"})
    assert rec.order == EARNINGS_NODES[:6]


@pytest.mark.parametrize("flag", ["quarterly_only", "guidance_only"])
def test_earnings_q4_is_skipped_for_quarterly_only_and_guidance_only(monkeypatch, flag):
    graph, rec = _earnings(monkeypatch, {"mongodb_save": _status("saved")})
    graph.invoke({"ticker": "ACME", flag: True})
    assert rec.order == EARNINGS_NODES[:7]


def test_earnings_state_is_filtered_to_the_declared_keys(monkeypatch):
    """KB-4: undeclared input keys (``replace``) never reach a step, and
    undeclared keys a step returns are dropped."""
    graph, rec = _earnings(
        monkeypatch,
        {
            "fetch_filing": lambda s: {"status": "fetched", "not_declared": 1},
            "mongodb_save": _status("saved"),
        },
    )
    out = graph.invoke({"ticker": "ACME", "replace": True, "reload": True})
    assert "replace" not in rec.seen("fetch_filing")
    assert "not_declared" not in rec.seen("detect_period")
    assert out == {"ticker": "ACME", "status": "saved"}


def test_earnings_updates_merge_and_none_means_no_update(monkeypatch):
    graph, rec = _earnings(
        monkeypatch,
        {
            "detect_period": lambda s: {"cik": "1"},
            "check_period": lambda s: {},
            "load_company_concepts": lambda s: {"status": None},
            "mongodb_save": _status("saved"),
        },
    )
    out = graph.invoke({"ticker": "ACME", "status": "start"})
    assert rec.seen("check_period") == {"ticker": "ACME", "status": "start", "cik": "1"}
    assert rec.seen("agent_document_pipeline")["status"] is None
    assert out == {"ticker": "ACME", "status": "saved", "cik": "1"}


def test_earnings_values_are_passed_by_reference(monkeypatch):
    shared = {"rows": [1]}
    graph, rec = _earnings(
        monkeypatch,
        {"fetch_filing": lambda s: (s["concept_metrics"]["rows"].append(2), {})[1]},
    )
    out = graph.invoke({"ticker": "ACME", "concept_metrics": shared})
    assert out["concept_metrics"] is shared and shared == {"rows": [1, 2]}


def test_earnings_empty_input(monkeypatch):
    graph, rec = _earnings(monkeypatch, {"mongodb_save": _status("saved")})
    graph.invoke({})
    assert rec.seen("fetch_filing") == {}


@pytest.mark.parametrize("bad", [None, 5])
def test_earnings_none_or_non_dict_return_fails_in_the_hook(monkeypatch, bad):
    graph, rec = _earnings(monkeypatch, {"detect_period": lambda s: bad})
    with pytest.raises(AttributeError, match="has no attribute 'get'"):
        graph.invoke({"ticker": "ACME"})
    assert rec.order == ["fetch_filing", "detect_period"]


def test_earnings_step_exception_fails_the_run(monkeypatch):
    def fail(_s):
        raise KeyError("boom")

    graph, rec = _earnings(monkeypatch, {"check_period": fail})
    out = graph.invoke({"ticker": "ACME"})
    assert rec.order == EARNINGS_NODES[:3]
    assert out["status"] == "failed"
    assert out["error"] == "check_period_node raised: 'boom'"


def test_earnings_keyboard_interrupt_propagates(monkeypatch):
    def stop(_s):
        raise KeyboardInterrupt

    graph, rec = _earnings(monkeypatch, {"fetch_filing": stop})
    with pytest.raises(KeyboardInterrupt):
        graph.invoke({"ticker": "ACME"})


def test_earnings_guidance_only_graph(monkeypatch):
    graph, rec = _earnings(monkeypatch, guidance_only=True)
    graph.invoke({"ticker": "ACME", "guidance_only": True})
    assert rec.order == [
        "fetch_filing",
        "detect_period",
        "extract_guidance_only",
        "save_guidance",
    ]
    graph, rec = _earnings(
        monkeypatch, {"detect_period": _status("failed")}, guidance_only=True
    )
    graph.invoke({"ticker": "ACME"})
    assert rec.order == ["fetch_filing", "detect_period"]


def test_earnings_graph_runs_from_a_thread_with_a_marked_running_loop(monkeypatch):
    """Playwright's sync API leaves an asyncio loop marked running."""
    graph, rec = _earnings(monkeypatch, {"mongodb_save": _status("saved")})
    marker = asyncio.new_event_loop()
    asyncio._set_running_loop(marker)
    try:
        graph.invoke({"ticker": "ACME"})
    finally:
        asyncio._set_running_loop(None)
        marker.close()
    assert rec.order == EARNINGS_NODES and rec.threads == {threading.get_ident()}


def test_earnings_graph_is_safe_to_share_between_threads(monkeypatch):
    graph, rec = _earnings(
        monkeypatch,
        {"mongodb_save": lambda s: {"status": "saved", "cik": s["ticker"]}},
    )
    results: dict[str, dict] = {}

    def run(t):
        results[t] = graph.invoke({"ticker": t})

    threads = [threading.Thread(target=run, args=(f"T{i}",)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == {
        f"T{i}": {"ticker": f"T{i}", "status": "saved", "cik": f"T{i}"}
        for i in range(6)
    }


# ── filings (home-grown runner today) ────────────────────────────────────────

FILINGS_ORDER = [
    "fetch_filing",
    "xbrl_extract",
    "normalize_bundle",
    "revenue_cost_breakdowns",
    "validate",
    "hierarchy_agent",
    "validate_final",
    "decide",
    "persist",
    "extract_guidance",
    "save_guidance",
]


def _filings(
    monkeypatch, updates: dict[str, Update] | None = None, guidance=None, **kw
):
    from gotham.application.filings import pipeline
    from gotham.infrastructure.config import filings as config

    monkeypatch.setattr(config, "GUIDANCE_ENABLED", guidance is not None)
    rec = Recorder()
    updates = updates or {}
    factories = {
        "make_fetch_filing_node": "fetch_filing",
        "make_xbrl_extract_node": "xbrl_extract",
        "make_normalize_node": "normalize_bundle",
        "make_revenue_cost_breakdown_node": "revenue_cost_breakdowns",
        "make_hierarchy_agent_node": "hierarchy_agent",
        "make_decide_node": "decide",
        "make_persist_node": "persist",
        "make_guidance_extract_node": "extract_guidance",
        "make_guidance_save_node": "save_guidance",
    }
    for factory, name in factories.items():
        node = rec.node(name, updates.get(name))
        monkeypatch.setattr(pipeline, factory, lambda *a, _n=node, **k: _n)
    validates = iter(["validate", "validate_final"])

    def make_validate(*a, **k):
        name = next(validates)
        return rec.node(name, updates.get(name))

    monkeypatch.setattr(pipeline, "make_validate_node", make_validate)
    if guidance is not None:
        monkeypatch.setattr(
            pipeline, "make_guidance_extract_node", lambda **k: guidance
        )
    return pipeline.build_filing_graph(object(), **kw), rec


def test_filings_happy_path_follows_the_routing_table(monkeypatch):
    graph, rec = _filings(monkeypatch, {"persist": lambda s: {**s, "status": "saved"}})
    out = graph.invoke({"cik": "1", "status": "start", "anything": 1})
    assert rec.order == FILINGS_ORDER
    assert out == {"cik": "1", "status": "saved", "anything": 1}
    assert rec.threads == {threading.get_ident()}


@pytest.mark.parametrize("stop_at", FILINGS_ORDER[:8])
def test_filings_failed_or_skipped_ends_the_run(monkeypatch, stop_at):
    graph, rec = _filings(monkeypatch, {stop_at: lambda s: {**s, "status": "skipped"}})
    graph.invoke({"cik": "1"})
    assert rec.order == FILINGS_ORDER[: FILINGS_ORDER.index(stop_at) + 1]


def test_filings_guidance_runs_only_after_a_save(monkeypatch):
    graph, rec = _filings(
        monkeypatch, {"persist": lambda s: {**s, "status": "blocked"}}
    )
    out = graph.invoke({"cik": "1"})
    assert rec.order == FILINGS_ORDER[:9] and out["status"] == "blocked"


def test_filings_step_result_replaces_the_state(monkeypatch):
    graph, rec = _filings(
        monkeypatch,
        {
            "fetch_filing": lambda s: {"cik": s["cik"], "new": 1},  # drops "extra"
            "persist": lambda s: {**s, "status": "saved"},
        },
    )
    out = graph.invoke({"cik": "1", "extra": True})
    assert rec.seen("fetch_filing") == {"cik": "1", "extra": True}
    assert rec.seen("xbrl_extract") == {"cik": "1", "new": 1}
    assert out == {"cik": "1", "new": 1, "status": "saved"}


def test_filings_values_are_passed_by_reference(monkeypatch):
    shared = {"rows": [1]}
    graph, rec = _filings(monkeypatch, {"persist": lambda s: {**s, "status": "saved"}})
    out = graph.invoke({"cik": "1", "doc": shared})
    assert rec.seen("decide")["doc"] is shared and out["doc"] is shared


def test_filings_step_exception_fails_the_run(monkeypatch):
    def fail(_s):
        raise KeyError("boom")

    graph, rec = _filings(monkeypatch, {"decide": fail})
    out = graph.invoke({"cik": "1"})
    # HAR-7 (D-87): a KeyError is a programming error by type, so recovery
    # escalates at once (it used to retry: the message lacked "keyerror:")
    assert rec.order == FILINGS_ORDER[: FILINGS_ORDER.index("decide")] + ["decide"]
    assert out["status"] == "failed"


def test_filings_graph_lists_its_steps(monkeypatch):
    graph, _ = _filings(monkeypatch)
    assert set(graph.get_graph().nodes) == {"__start__", "__end__", *FILINGS_ORDER}


def test_filings_guidance_only_graph(monkeypatch):
    from gotham.application.filings import pipeline

    rec = Recorder()
    monkeypatch.setattr(
        pipeline,
        "make_guidance_extract_node",
        lambda **k: rec.node("extract_guidance", _status("failed")),
    )
    monkeypatch.setattr(
        pipeline, "make_guidance_save_node", lambda **k: rec.node("save_guidance")
    )
    out = pipeline.build_guidance_only_graph().invoke({"cik": "1"})
    # static edge: save runs even after a failed extraction; state replaced
    assert rec.order == ["extract_guidance", "save_guidance"]
    assert out["status"] == "failed" and "cik" not in out


# ── company (home-grown runner today) ────────────────────────────────────────


def test_company_graph_runs_every_step_whatever_the_status(monkeypatch):
    from gotham.application.filings import company_pipeline as cp

    rec = Recorder()
    monkeypatch.setattr(
        cp,
        "make_quarterly_node",
        lambda *a, **k: rec.node("quarterly_deaccumulation", _status("failed")),
    )
    monkeypatch.setattr(
        cp,
        "make_companyfacts_node",
        lambda *a, **k: rec.node(
            "companyfacts_reconciliation", lambda s: {"status": "x"}
        ),
    )
    monkeypatch.setattr(
        cp,
        "make_merge_breakdowns_node",
        lambda *a, **k: rec.node("merge_duplicate_breakdowns"),
    )
    monkeypatch.setattr(
        cp,
        "make_align_signs_node",
        lambda *a, **k: rec.node("align_sign_conventions"),
    )
    monkeypatch.setattr(
        cp, "make_company_lines_node", lambda *a, **k: rec.node("keep_company_lines")
    )
    monkeypatch.setattr(
        cp, "make_metric_keys_node", lambda *a, **k: rec.node("give_metric_keys")
    )
    monkeypatch.setattr(
        cp, "make_stock_splits_node", lambda *a, **k: rec.node("adjust_stock_splits")
    )
    monkeypatch.setattr(
        cp, "make_stock_audit_node", lambda *a, **k: rec.node("stock_audit")
    )
    out = cp.build_company_graph(quarterly_service=object()).invoke({"cik": "1"})
    assert rec.order == [
        "quarterly_deaccumulation",
        "companyfacts_reconciliation",
        "merge_duplicate_breakdowns",
        "keep_company_lines",
        "align_sign_conventions",
        "give_metric_keys",
        "adjust_stock_splits",
        "stock_audit",
    ]
    assert out == {"status": "x"}


def test_filings_persist_is_never_retried(monkeypatch):
    """HAR-8 (D-88): persist can run deletes before it raises, so even a
    transient error fails the run instead of re-running the step."""

    def flaky(_s):
        raise TimeoutError("mongo write timed out")

    graph, rec = _filings(monkeypatch, {"persist": flaky})
    out = graph.invoke({"cik": "1"})
    assert rec.order.count("persist") == 1
    assert out["status"] == "failed"


def test_transient_failures_of_other_steps_are_still_retried(monkeypatch):
    def flaky(_s):
        raise TimeoutError("read timed out")

    graph, rec = _filings(monkeypatch, {"decide": flaky})
    graph.invoke({"cik": "1"})
    assert rec.order.count("decide") == 2


def _filings_with_guidance(monkeypatch, updates, guidance_fn, **kw):
    return _filings(monkeypatch, updates, guidance=guidance_fn, **kw)


def _blocking_guidance():
    from gotham.harness.orchestration import deadline

    started, stopped = threading.Event(), threading.Event()

    def guidance(state):
        started.set()
        try:
            while True:
                deadline.check_budget()
                time.sleep(0.01)
        finally:
            stopped.set()

    return guidance, started, stopped


@pytest.mark.parametrize("failing", ["validate", "decide"])
def test_guidance_thread_is_cancelled_when_the_run_ends_early(monkeypatch, failing):
    """HAR-9 (D-89): every END route cancels the background guidance task."""
    guidance, started, stopped = _blocking_guidance()
    graph, _ = _filings_with_guidance(
        monkeypatch,
        {
            "normalize_bundle": lambda s: {**s, "status": "normalized"},
            failing: lambda s: {**s, "status": "failed"},
        },
        guidance,
    )
    graph.invoke({"cik": "1"})
    assert started.wait(5) and stopped.wait(5)


def test_guidance_join_times_out_and_cancels(monkeypatch):
    guidance, started, stopped = _blocking_guidance()
    graph, rec = _filings_with_guidance(
        monkeypatch,
        {
            "normalize_bundle": lambda s: {**s, "status": "normalized"},
            "persist": lambda s: {**s, "status": "saved"},
        },
        guidance,
        guidance_timeout_s=0.1,
    )
    graph.invoke({"cik": "1"})
    assert stopped.wait(5)
    saved = rec.seen("save_guidance")
    assert saved["guidance_records"] == []
    assert "timed out" in saved["guidance_extract"]["error"]
    assert "_guidance_future" not in saved


def test_guidance_result_is_joined_when_ready(monkeypatch):
    graph, rec = _filings_with_guidance(
        monkeypatch,
        {
            "normalize_bundle": lambda s: {**s, "status": "normalized"},
            "persist": lambda s: {**s, "status": "saved"},
        },
        lambda s: {**s, "guidance_records": [{"g": 1}], "guidance_extract": {"n": 1}},
    )
    graph.invoke({"cik": "1"})
    assert rec.seen("save_guidance")["guidance_records"] == [{"g": 1}]
