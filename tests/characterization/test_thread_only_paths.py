"""Pin code paths that until now ran only inside unjoined background threads.

The filing graph runs some agents (recovery judge, HTML table search, revenue /
cost breakdowns) in background work that can outlive the test that started it
(audit HAR-9, fixed in Stage 5). Their lines were measured only when a thread
won the race, so coverage varied between runs (decisions D-18). These tests call
the same functions directly, so the behavior is pinned and measured every run.
They pin CURRENT behavior.
"""

from __future__ import annotations

import logging

import pytest

from gotham.application.filings.agents.breakdowns.agent import (
    _find_primary_concept_item,
)
from gotham.harness.orchestration.recovery import _ask_recover_agent
from gotham.application.filings.tools.html_table import build_html_table_tools

# ── recovery judge (filings_agent/recovery.py) ───────────────────────────────


class _Reply:
    def __init__(self, content):
        self.content = content


class _Judge:
    def __init__(self, reply):
        self.reply = reply
        self.prompts: list[str] = []

    def invoke(self, prompt):
        self.prompts.append(prompt)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


SUMMARY = {"node": "persist", "error": "timeout talking to Mongo", "attempt": 1}


def test_recovery_judge_without_llm_returns_none():
    assert _ask_recover_agent(SUMMARY, None) is None


@pytest.mark.parametrize("action", ["retry", "escalate"])
def test_recovery_judge_returns_the_parsed_decision(action):
    judge = _Judge(_Reply(f'{{"action": "{action}", "reason": "because"}}'))
    assert _ask_recover_agent(SUMMARY, judge) == {"action": action, "reason": "because"}
    (prompt,) = judge.prompts
    assert prompt.startswith("You are a pipeline recovery judge.")
    assert '"node": "persist"' in prompt


def test_recovery_judge_accepts_a_plain_string_reply():
    judge = _Judge('{"action": "retry", "reason": "transient"}')
    assert _ask_recover_agent(SUMMARY, judge) == {
        "action": "retry",
        "reason": "transient",
    }


@pytest.mark.parametrize(
    "reply",
    [_Reply('{"action": "ignore"}'), _Reply("not json at all"), _Reply("")],
)
def test_recovery_judge_without_a_valid_action_returns_none(reply):
    assert _ask_recover_agent(SUMMARY, _Judge(reply)) is None


def test_recovery_judge_failure_is_logged_and_returns_none(caplog):
    with caplog.at_level(
        logging.WARNING, logger="gotham.harness.orchestration.recovery"
    ):
        assert (
            _ask_recover_agent(SUMMARY, _Judge(RuntimeError("provider down"))) is None
        )
    assert "recovery judge unavailable for persist: provider down" in caplog.text


# ── HTML table search (filings_agent/tools/html_table_tools.py) ──────────────


def _find_tool(**kwargs):
    tools = {t.name: t for t in build_html_table_tools(**kwargs)}
    return tools["find_html_table_by_value"]


def test_find_by_value_without_html_says_so():
    tool = _find_tool(html_text=None, accession_number=None)
    assert (
        tool.invoke({"value": "1000"})
        == "HTML filing not available locally for this accession."
    )


def test_find_by_value_with_empty_value_asks_for_one():
    tool = _find_tool(
        html_text="<table><tr><td>Revenue</td><td>1,000</td></tr></table>"
    )
    assert tool.invoke({"value": ""}) == "Pass a non-empty numeric value to search."


def test_find_by_value_reports_the_tokens_it_tried_when_nothing_matches():
    tool = _find_tool(
        html_text="<table><tr><td>Revenue</td><td>1,000</td></tr></table>"
    )
    assert tool.invoke({"value": "2500000"}) == (
        "No HTML table cell matched '2500000' (tried: 2,500,000, 2500000, 2,500, 2500, 2.5, 2.50)."
    )


# ── primary concept choice (filings_agent/nodes/revenue_cost_breakdowns.py) ──


def test_primary_cost_item_falls_back_to_the_label_when_the_tag_is_custom():
    concepts = [
        {
            "concept": "custom:CostOfGoodsAndServicesSoldNet",
            "label": "Cost of sales",
            "value": 600.0,
        },
        {"concept": "custom:Other", "label": "Other costs", "value": 900.0},
    ]
    assert _find_primary_concept_item(concepts, "cost_of_revenue") is concepts[0]


def test_primary_revenue_item_by_label_skips_cost_and_deferred_lines():
    concepts = [
        {"concept": "custom:NetSales", "label": "Net sales", "value": 1000.0},
        {"concept": "custom:DeferredRev", "label": "Deferred revenue", "value": 5000.0},
        {"concept": "custom:CostRev", "label": "Cost of revenue", "value": 700.0},
        {
            "concept": "custom:Abstract",
            "label": "Revenue",
            "value": 9.0,
            "abstract": True,
        },
    ]
    assert _find_primary_concept_item(concepts, "revenue") is concepts[0]


def test_primary_item_is_none_without_a_candidate():
    assert (
        _find_primary_concept_item(
            [{"concept": "x:Y", "label": "Assets", "value": 1.0}], "revenue"
        )
        is None
    )
