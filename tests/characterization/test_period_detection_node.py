"""Characterization: the earnings period-detection node around its agent loop.

The loop is replaced by a stub that feeds the agent's final reply through
the real result parser; the company lookup and memory are stubbed. Pins the
node's outcomes (skipped / failed / detected) and the system prompt's memory
additions. Recorded before C9 changed the parser (D-61).
"""

from __future__ import annotations

import pytest

from tests.support.golden import assert_golden_json

COMPANY = {
    "cik": "0000320193",
    "industry": {"sector": "Tech"},
    "fiscal_year_end_month": 9,
    "fiscal_year_end_code": "0930",
}

REPLIES = {
    "quarterly": '```json\n{"period_type": "quarterly", "period_end": "2024-06-29", '
    '"quarter": 3, "fiscal_year": 2024, "period_label": "Three Months Ended June 29, 2024"}\n```',
    "annual": 'Result: {"period_type": "annual", "period_end": "2024-09-28", '
    '"fiscal_year": 2024, "period_label": "Fiscal Year Ended September 28, 2024"}',
    "bad_type": '{"period_type": "monthly", "period_end": "2024-06-29"}',
    "not_json": "I could not find the period.",
    "rule_breaking": '{"period_type": "quarterly", "period_end": "2024-06-29", '
    '"quarter": 7, "fiscal_year": 2024, "period_label": "x"}',
}


def _run(monkeypatch, reply, company=COMPANY, lookup_error=None, memory=False):
    from gotham.application.earnings.agents import period
    from gotham.infrastructure.config import earnings as cfg
    from gotham.infrastructure.storage.mongo import earnings_values

    seen: dict = {}

    def fake_loop(**kwargs):
        seen["system_prompt_tail"] = kwargs["system_prompt"][-400:]
        seen["tools"] = [t.name for t in kwargs["tools"]]
        return None if reply is None else kwargs["parse_final_result"](reply)

    def lookup(ticker):
        if lookup_error:
            raise RuntimeError(lookup_error)
        return company

    monkeypatch.setattr(period, "run_agent_loop", fake_loop)
    monkeypatch.setattr(earnings_values, "get_company_by_ticker", lookup)
    monkeypatch.setattr(cfg, "MEMORY_ENABLED", memory)
    if memory:
        from gotham.application.earnings import memory as mem

        monkeypatch.setattr(
            mem,
            "recall_memory",
            lambda cik, types: {"local_block": "KNOWN: quarterly filer"},
        )
    state = {
        "ticker": "AAPL",
        "raw_text": "line one\nline two",
        "company_name": "Apple",
    }
    out = period.detect_period_node(state)
    return {
        "status": out.get("status"),
        "error": out.get("error"),
        "detected_period": out.get("detected_period"),
        "cik": out.get("cik"),
        "loop": seen,
    }


@pytest.mark.parametrize("case", sorted(REPLIES) + ["no_result"])
def test_period_node_outcomes(monkeypatch, case):
    out = _run(monkeypatch, REPLIES.get(case))
    assert_golden_json(f"characterization/period_node_{case}.json", out)


def test_period_node_ignores_memory(monkeypatch):
    """EA-6 (D-96): the period agent decides which collection values go into,
    so memory never reaches its prompt or its tools."""
    with_memory = _run(monkeypatch, REPLIES["quarterly"], memory=True)
    without = _run(monkeypatch, REPLIES["quarterly"], memory=False)
    assert with_memory == without
    assert "KNOWN: quarterly filer" not in str(with_memory)


@pytest.mark.parametrize("lookup_error", [None, "db down"])
def test_period_node_without_company(monkeypatch, lookup_error):
    out = _run(
        monkeypatch, REPLIES["quarterly"], company=None, lookup_error=lookup_error
    )
    assert out["status"] == "skipped" and out["loop"] == {}
    assert "we don't have historical data" in out["error"]
