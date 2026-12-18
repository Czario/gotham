"""Failure and skip paths of the filing steps, the batch runner and the stock audit."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from gotham.application.filings import batch
from gotham.application.filings.agents.stock_audit import agent as stock_audit
from gotham.application.filings.steps import company, normalize, validate
from tests.unit.agent.test_untagged_rows_and_valued_rows import _bundle


class Audit:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, name: str, **fields: Any) -> None:
        self.events.append((name, fields))


class Session:
    def __init__(self, saved: bool = False) -> None:
        self.saved = saved
        self.filings: list[dict[str, Any]] = []
        self.companies: list[dict[str, Any]] = []

    def is_saved(self, accession: str) -> bool:
        return self.saved

    def record_filing(self, **kw: Any) -> None:
        self.filings.append(kw)

    def record_company(self, **kw: Any) -> None:
        self.companies.append(kw)


class Boom:
    def invoke(self, state: dict) -> dict:
        raise RuntimeError("graph broke")


# ── batch ───────────────────────────────────────────────────────────────────


def test_a_saved_filing_is_skipped_and_reported():
    audit, seen = Audit(), []
    out = batch.run_batch(
        Boom(),
        [{"cik": "1", "accession_number": "A-1", "form_type": "10-K"}],
        session=Session(saved=True),
        audit=audit,
        on_result=seen.append,
    )
    assert out["summary"]["counts"] == {"skipped": 1}
    assert [e[0] for e in audit.events] == ["filing_skipped", "batch_end"]
    assert seen[0]["status"] == "skipped"


def test_a_failing_filing_does_not_stop_the_batch_and_is_recorded():
    audit, session = Audit(), Session()
    out = batch.run_batch(
        Boom(),
        [{"cik": "1", "accession_number": "A-1", "form_type": "10-K"}],
        session=session,
        audit=audit,
    )
    assert out["results"][0]["error"] == "RuntimeError: graph broke"
    assert session.filings[0]["status"] == "failed"
    assert [e[0] for e in audit.events] == ["filing_start", "filing_end", "batch_end"]


def test_a_failing_company_stage_is_recorded():
    audit, session = Audit(), Session()
    final = batch.run_company_stage(
        Boom(), cik="1", ticker="ACME", statements=[{}], session=session, audit=audit
    )
    assert final["status"] == "failed"
    assert session.companies[0]["error"] == "RuntimeError: graph broke"
    assert [e[0] for e in audit.events] == ["company_start", "company_end"]


# ── company steps ───────────────────────────────────────────────────────────


class Recon:
    def __init__(self, stats: dict | None = None, fail: bool = False) -> None:
        self.stats, self.fail = stats or {"filled": 0}, fail

    def reconcile_company(self, cik: str, frequency: str, include_edge: bool) -> dict:
        if self.fail:
            raise RuntimeError("companyfacts down")
        return self.stats


def _recon(node_provider: Any, **state: Any) -> dict:
    return company.make_companyfacts_node(node_provider)({"cik": "1", **state})


def test_reconciliation_can_be_switched_off_per_run():
    out = _recon(Recon(), enable_reconciliation=False)
    assert out["reconciliation"]["status"] == "disabled"


def test_a_provider_that_raises_means_no_service():
    def broken() -> Any:
        raise RuntimeError("no service")

    assert _recon(broken)["reconciliation"]["status"] == "unavailable"


def test_a_service_object_is_used_directly_and_withheld_values_are_counted():
    out = _recon(Recon({"filled": 2, "skipped_unverified": 1}))
    assert out["reconciliation"]["status"] == "withheld"
    assert out["reconciliation"]["filled"] == 4
    assert out["status"] == "reconciled"


def test_a_failing_reconciliation_fails_the_stage_without_raising():
    out = _recon(Recon(fail=True))
    assert out["reconciliation"]["status"] == "failed" and out["status"] == "failed"


def test_merge_breakdowns_needs_a_database_and_a_company():
    node = company.make_merge_breakdowns_node(None)
    assert node({"cik": "1"})["status"] == "breakdowns_merged"


@pytest.mark.parametrize("fails", [False, True])
def test_merge_breakdowns_reports_stats_or_the_error(monkeypatch, fails):
    from gotham.application.normalization import duplicate_breakdowns as dup

    def merge(db: Any, cik: str) -> dict:
        if fails:
            raise RuntimeError("merge broke")
        return {"merged": 2}

    monkeypatch.setattr(dup, "merge_duplicate_breakdowns", merge)
    out = company.make_merge_breakdowns_node(object())({"cik": "1"})
    assert out["breakdown_merge"] == (
        {"error": "merge broke"} if fails else {"merged": 2}
    )
    assert out["status"] == "breakdowns_merged"


# ── normalize and validate steps ────────────────────────────────────────────


def test_untagged_rows_are_reported_and_a_missing_presentation_is_tolerated(
    monkeypatch,
):
    reported: list[str] = []

    def no_presentation(**kw: Any) -> Any:
        raise RuntimeError("no presentation")

    monkeypatch.setattr(
        normalize,
        "sec_sources",
        lambda: SimpleNamespace(
            build_sec_presentation_snapshot=no_presentation,
            untagged_statement_rows=lambda html, tagged: [
                {
                    "label": "Other items, net",
                    "value": -5.0,
                    "context_id": "cur",
                    "after_concept": "us-gaap:CostOfRevenue",
                }
            ],
        ),
    )
    monkeypatch.setattr(normalize, "report_source", lambda m, **k: reported.append(m))
    bundle = _bundle()
    service = SimpleNamespace(normalize_statement_to_bundle=lambda *a: bundle)
    out = normalize.make_normalize_node(service)(
        {
            "statement_docs": [{}],
            "html_text": "<ix:nonFraction>",
            "accession_number": "A-1",
        }
    )
    assert out["status"] == "normalized" and out["sec_presentation"] is None
    assert "1 untagged row(s)" in reported[0] and "OtherItemsNet" in reported[0]


def test_a_failure_reading_untagged_rows_never_blocks_the_filing(monkeypatch, caplog):
    def broken(*a: Any) -> Any:
        raise RuntimeError("html unreadable")

    monkeypatch.setattr(normalize, "_add_untagged_rows", broken)
    monkeypatch.setattr(
        normalize,
        "sec_sources",
        lambda: SimpleNamespace(build_sec_presentation_snapshot=lambda **k: {}),
    )
    service = SimpleNamespace(normalize_statement_to_bundle=lambda *a: _bundle())
    with caplog.at_level(logging.WARNING):
        out = normalize.make_normalize_node(service)(
            {"statement_docs": [{}], "html_text": "<ix:nonFraction>"}
        )
    assert out["status"] == "normalized"
    assert "untagged-row reading failed" in caplog.text


def test_a_dropped_comparative_slice_is_a_finding_that_needs_no_decision(monkeypatch):
    warning = {"type": "comparative_slice_dropped", "severity": "low"}
    monkeypatch.setattr(
        validate, "filter_valid_comparative_slices", lambda bundles: [dict(warning)]
    )
    out = validate.make_validate_node()({"bundles": [], "cik": "1"})
    assert {**warning, "needs_decision": False} in out["findings"]


# ── stock audit ─────────────────────────────────────────────────────────────


def test_a_failing_stock_audit_never_fails_the_company_stage(monkeypatch):
    def broken(*a: Any, **k: Any) -> Any:
        raise RuntimeError("audit broke")

    monkeypatch.setattr(stock_audit, "run_complete_stock_audit", broken)
    out = stock_audit.make_stock_audit_node()({"cik": "1"})
    assert out["stock_audit"] == {
        "status": "failed",
        "error": "audit broke",
        "total_issues": 0,
    }
    assert out["status"] == "finalized"
