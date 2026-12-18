"""Edges of the run report, the filings loop's wait log and the derivation helpers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from gotham.application.reporting import run_report
from gotham.domain.statements.derivation import is_balance
from gotham.harness.loop import filings_loop


def test_there_is_nothing_to_snapshot_without_a_database_or_a_company():
    assert run_report.snapshot_company_state(None, "320193").concepts == {}
    assert run_report.snapshot_company_state(object(), "").concepts == {}


def _stored(**over: Any) -> dict[str, Any]:
    return {
        "concept_id": "c1", "concept": "Revenues", "label": "Revenue",
        "statement_type": "income", "cadence": "quarterly", "fiscal_year": 2026,
        "quarter": 1, "period": "FY2026 Q1", "value": 10.0, "form_type": "8-K",
        "earning_data": True, "accession_number": "A-1", "currency": "USD",
        "calculated": False, **over,
    }  # fmt: skip


def test_an_8k_value_left_alone_by_a_10q_load_is_listed_as_retained():
    key = ("quarterly", "c1", 2026, 1)
    snap = run_report.CompanyStateSnapshot(cik="0000320193", concepts={key: _stored()})
    stage = run_report.diff_stage(snap, snap, stage_name="10-Q", stage_forms=["10-Q"])
    (kept,) = stage["concepts"]["retained_from_earnings"]
    assert (kept["concept"], kept["form_type"], kept["value"]) == (
        "Revenues",
        "8-K",
        10.0,
    )


def test_a_wait_log_of_zero_seconds_is_off(monkeypatch):
    monkeypatch.setattr(
        filings_loop, "_settings", lambda: SimpleNamespace(LLM_WAIT_LOG_SECONDS=0)
    )
    policy = filings_loop.FilingsLoopPolicy(
        ticker="ACME", max_retries=1, finalize_name="f", finalize_description=None,
        parse_final_result=lambda s: None, recovery_regex=__import__("re").compile("x"),
        on_event=None, before_tool_callback=None, after_tool_callback=None,
        finalize_validator=None,
    )  # fmt: skip
    ran = []
    with policy._waiting_log(1, "deepseek"):
        ran.append(True)
    assert ran == [True]


def test_only_a_mapping_can_be_a_balance():
    assert is_balance(None) is False
    assert is_balance("instant") is False
    assert is_balance({"instant": True}) is True
