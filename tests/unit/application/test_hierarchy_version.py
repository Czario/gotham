"""CONC-1b (D-103): persist writes a hierarchy plan only over the stored rows
it was made from.

The hierarchy step records a fingerprint of each statement's stored rows
(placement fields only). Persist, under the company lock (CONC-1a), reads
the rows again before writing anything; if any statement's rows changed in
between (another job, the fix-hierarchy CLI), the step fails with a
retryable "stored hierarchy changed" error and writes nothing.
"""

from __future__ import annotations

import copy

import pytest
from bson import ObjectId

from gotham.application import company_lock as cl
from gotham.domain.concepts.hierarchy_version import (
    fingerprint_rows,
    statement_key,
)
from gotham.domain.errors import StoredHierarchyChangedError
from tests.unit.agent.test_hierarchy_agent_unified import _bundle, _Service


def _rows():
    return [
        {
            "_id": ObjectId("65f000000000000000000001"),
            "concept": "us-gaap:Revenues",
            "path": "001",
            "order_key": "a",
            "dimension_concept": False,
        },
        {
            "_id": ObjectId("65f000000000000000000002"),
            "concept": "us-gaap:CostOfRevenue",
            "path": "002",
            "order_key": "b",
            "dimension_concept": False,
            "aliases": ["us-gaap:CostOfGoodsSold", "custom:Cost"],
        },
    ]


# ── the fingerprint ──────────────────────────────────────────────────────────


def test_fingerprint_ignores_row_order_and_non_placement_fields():
    rows = _rows()
    noisy = [dict(r, latest_value=1.0, updated_at="2026-12-07") for r in rows]
    noisy[1]["aliases"] = list(reversed(noisy[1]["aliases"]))
    assert fingerprint_rows(list(reversed(noisy))) == fingerprint_rows(rows)


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: rows[0].update(path="003"),
        lambda rows: rows[1].update(parent_header="custom:Group"),
        lambda rows: rows[1].update(order_key="c"),
        lambda rows: rows[1].update(aliases=["us-gaap:CostOfGoodsSold"]),
        lambda rows: rows.pop(),
        lambda rows: rows.append(
            {"_id": ObjectId(), "concept": "custom:New", "path": "004"}
        ),
    ],
)
def test_fingerprint_changes_when_placement_changes(change):
    rows = _rows()
    before = fingerprint_rows(rows)
    change(rows)
    assert fingerprint_rows(rows) != before


def test_empty_statement_has_a_fingerprint():
    assert fingerprint_rows([]) == fingerprint_rows([])
    assert fingerprint_rows([]) != fingerprint_rows(_rows())


def test_computed_rows_are_no_conflict():
    """The ratio engine adds its margin rows at any time (D-253)."""
    from gotham.domain.concepts.hierarchy_version import (
        describe_changes,
        placement_snapshot,
    )

    rows = _rows()
    margin = {"_id": ObjectId(), "concept": "system:NetMargin", "path": "100.003"}
    assert fingerprint_rows([*rows, margin]) == fingerprint_rows(rows)
    assert describe_changes(placement_snapshot(rows), [*rows, margin]) == []


def test_error_is_retryable_text():
    from gotham.harness.orchestration.failure_rules import job_is_retryable

    exc = StoredHierarchyChangedError(["10-Q|income"])
    assert exc.retryable is True
    assert "stored hierarchy changed" in str(exc) and "10-Q|income" in str(exc)
    assert job_is_retryable(str(exc))


# ── the hierarchy step records it ────────────────────────────────────────────


def test_hierarchy_step_records_the_fingerprint_it_read():
    from gotham.application.filings.steps.hierarchy import make_hierarchy_agent_node

    rows = _rows()
    bundle = _bundle(
        [
            {"concept": "us-gaap:Revenues", "label": "Revenues", "value": 10.0},
            {"concept": "us-gaap:CostOfRevenue", "label": "Cost", "value": 4.0},
        ]
    )
    out = make_hierarchy_agent_node(_Service(rows))(
        {"cik": "0000320193", "status": "validated", "bundles": [bundle]}
    )
    assert out["status"] == "hierarchy_agent_done"
    assert out["hierarchy_fingerprints"] == {
        statement_key("10-Q", "income"): fingerprint_rows(rows)
    }


# ── persist checks it under the lock ─────────────────────────────────────────


class _InsideLock:
    def __init__(self):
        self.inside = False

    def hold(self, key):
        from contextlib import contextmanager

        @contextmanager
        def held():
            self.inside = True
            try:
                yield
            finally:
                self.inside = False

        return held()


@pytest.fixture
def lock():
    saved = cl.get_company_lock()
    lock = _InsideLock()
    cl.configure_company_lock(lock)
    yield lock
    cl.configure_company_lock(saved)


def _run_persist(monkeypatch, lock, stored, recorded, snapshots=None):
    from gotham.application.filings.steps import persist

    calls: list[bool] = []
    monkeypatch.setattr(
        persist,
        "_persist_unlocked",
        lambda n, e, state: calls.append(lock.inside) or {**state, "status": "saved"},
    )
    state = {"cik": "0000320193", "bundles": [_bundle([])]}
    if recorded is not None:
        state["hierarchy_fingerprints"] = recorded
    if snapshots is not None:
        state["hierarchy_snapshots"] = snapshots
    return persist.make_persist_node(_Service(stored))(state), calls


def test_persist_writes_when_the_stored_rows_are_unchanged(monkeypatch, lock):
    rows = _rows()
    recorded = {statement_key("10-Q", "income"): fingerprint_rows(rows)}
    out, calls = _run_persist(monkeypatch, lock, rows, recorded)
    assert out["status"] == "saved" and calls == [True]


def test_persist_fails_retryably_and_writes_nothing_when_rows_changed(
    monkeypatch, lock
):
    from gotham.harness.orchestration.failure_rules import job_is_retryable

    rows = _rows()
    recorded = {statement_key("10-Q", "income"): fingerprint_rows(rows)}
    moved = copy.deepcopy(rows)
    moved[1]["path"] = "001.001"  # another job re-parented it meanwhile
    out, calls = _run_persist(monkeypatch, lock, moved, recorded)
    assert calls == []
    assert out["status"] == "failed"
    assert "stored hierarchy changed" in out["error"]
    assert "10-Q|income" in out["error"]
    assert job_is_retryable(out["error"])


def test_persist_without_a_recorded_fingerprint_is_unchecked(monkeypatch, lock):
    # graphs without the hierarchy step, or a degraded hierarchy step
    out, calls = _run_persist(monkeypatch, lock, _rows(), None)
    assert out["status"] == "saved" and calls == [True]


def test_statement_seeded_from_nothing_conflicts_when_rows_appear(monkeypatch, lock):
    recorded = {statement_key("10-Q", "income"): fingerprint_rows([])}
    out, calls = _run_persist(monkeypatch, lock, _rows(), recorded)
    assert calls == [] and "stored hierarchy changed" in out["error"]


def test_describe_changes_names_added_removed_and_moved_rows() -> None:
    from gotham.domain.concepts.hierarchy_version import (
        describe_changes,
        placement_snapshot,
    )

    rows = _rows()
    before = placement_snapshot(rows)
    now = copy.deepcopy(rows)
    now[0]["path"] = "009"  # moved
    removed = now.pop(1)  # removed
    now.append(
        {
            "_id": ObjectId("65f000000000000000000099"),
            "concept": "tsla:New",
            "path": "010",
            "dimension_concept": False,
        }
    )
    lines = describe_changes(before, now)
    assert any(ln.startswith("added tsla:New") for ln in lines)
    assert any(ln.startswith(f"removed {removed['concept']}") for ln in lines)
    assert any(
        ln.startswith("changed us-gaap:Revenues") and '"001" -> "009"' in ln
        for ln in lines
    )
    assert describe_changes(before, rows) == []


def test_describe_changes_stops_at_the_limit() -> None:
    from gotham.domain.concepts.hierarchy_version import (
        describe_changes,
        placement_snapshot,
    )

    now = [
        {"_id": ObjectId(), "concept": f"tsla:C{i}", "path": str(i)} for i in range(20)
    ]
    lines = describe_changes(placement_snapshot([]), now, limit=5)
    assert len(lines) == 6 and lines[-1] == "... and 15 more"


def test_persist_says_which_rows_changed(monkeypatch, lock, caplog) -> None:
    from gotham.domain.concepts.hierarchy_version import placement_snapshot

    rows = _rows()
    key = statement_key("10-Q", "income")
    moved = copy.deepcopy(rows)
    moved[1]["path"] = "001.001"
    with caplog.at_level("WARNING"):
        out, calls = _run_persist(
            monkeypatch,
            lock,
            moved,
            {key: fingerprint_rows(rows)},
            {key: placement_snapshot(rows)},
        )
    assert calls == [] and out["status"] == "failed"
    assert any(
        "10-Q|income stored rows changed us-gaap:CostOfRevenue" in m
        for m in caplog.messages
    )


def test_persist_diagnostic_never_fails_the_check(monkeypatch, lock) -> None:
    rows = _rows()
    key = statement_key("10-Q", "income")
    moved = copy.deepcopy(rows)
    moved[1]["path"] = "001.001"
    # a broken snapshot: the check still fails the job the usual way
    out, calls = _run_persist(
        monkeypatch, lock, moved, {key: fingerprint_rows(rows)}, {key: {"x": 1}}
    )
    assert calls == [] and "stored hierarchy changed" in out["error"]


# ── a filing that met a conflict is planned again (D-253) ────────────────────


class _Graph:
    """Fails with ``error`` the first ``failures`` times; spoils the docs it is given."""

    def __init__(self, failures, error):
        self.failures, self.error, self.seen = failures, error, []

    def invoke(self, state):
        self.seen.append(copy.deepcopy(state["statement_docs"]))
        state["statement_docs"][0]["data"] = "used"
        if len(self.seen) <= self.failures:
            return {**state, "status": "failed", "error": self.error}
        return {**state, "status": "saved"}


@pytest.mark.parametrize(
    ("failures", "error", "runs", "status"),
    [
        (1, str(StoredHierarchyChangedError(["10-Q|income"])), 2, "saved"),
        (9, str(StoredHierarchyChangedError(["10-Q|income"])), 3, "failed"),
        (9, "No values to write", 1, "failed"),
    ],
)
def test_filing_is_planned_again_after_a_conflict(failures, error, runs, status):
    from gotham.interface.cli.scraper_agent_write import _run_filing_graph

    graph = _Graph(failures, error)
    out = _run_filing_graph(
        graph, {"accession_number": "a", "statement_docs": [{"data": [1]}]}
    )
    assert out["status"] == status
    assert graph.seen == [[{"data": [1]}]] * runs


def test_a_conflict_that_stays_is_tried_again_after_the_load():
    from types import SimpleNamespace

    from gotham.interface.cli.scraper_filing import FilingRunMixin

    app = SimpleNamespace(
        financial_processor=None,
        _last_agent_outcome={"reason": str(StoredHierarchyChangedError(["x"]))},
    )
    assert FilingRunMixin._transient_failure_reason(app)
