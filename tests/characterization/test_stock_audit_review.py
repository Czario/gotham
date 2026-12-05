"""Characterization: the stock audit's LLM review (C8, before the legacy
``ADKLlmAgent`` it ran on was removed).

Pins what the model is sent and bound (tool names and descriptions), the
replies of the shared ``load_artifacts`` / ``load_memory`` / ``exit_loop``
tools, the returned review, and the quirk that the review is skipped when the
filings model name is not configured even though a chat model was passed in.
"""

from __future__ import annotations

import pytest
from bson import ObjectId

from tests.support.fake_llm import ScriptedChatModel, finalize, tool_call
from tests.support.golden import assert_golden_json


class _Col:
    def __init__(self, docs):
        self._docs = docs

    def find(self, query=None):
        return list(self._docs)


def _db():
    cid = ObjectId("65a000000000000000000001")
    concepts = [
        {
            "_id": cid,
            "cik": "0000320193",
            "statement_type": "income",
            "concept": "us-gaap:Bad",
            "path": "404",
            "order_key": "z",
        }
    ]
    return {
        "concepts_annual": _Col(concepts),
        "concept_values_annual": _Col([]),
        "concepts_quarterly": _Col([]),
        "concept_values_quarterly": _Col([]),
    }


@pytest.fixture
def configured(monkeypatch):
    from gotham.infrastructure.config import filings as config

    monkeypatch.setattr(config, "LLM_PROVIDER", "deepseek")
    monkeypatch.setattr(config, "MODEL_NAME", "some-model")
    return config


def test_stock_audit_review_conversation(configured):
    from gotham.application.filings.agents.stock_audit.agent import (
        run_complete_stock_audit,
    )

    llm = ScriptedChatModel(
        [
            tool_call("load_artifacts", "a1", artifact_names=""),
            tool_call("load_artifacts", "a2", artifact_names="hierarchy_issues,nope"),
            tool_call("load_memory", "m1", query="alias"),
            tool_call("exit_loop", "e1", reason="done"),
            finalize({"notes": "ok"}, "finalize_stock_audit"),
        ]
    )
    audit = run_complete_stock_audit("0000320193", target_db=_db(), chat_llm=llm)
    assert_golden_json(
        "characterization/stock_audit_review.json",
        {
            "agent_review": audit.get("agent_review"),
            "bound": [
                {"name": t.name, "description": t.description} for t in llm.bound_tools
            ],
            "calls": [
                [
                    {
                        "type": type(m).__name__,
                        "content": m.content,
                        "tool_call_id": getattr(m, "tool_call_id", None),
                    }
                    for m in c.messages
                ]
                for c in llm.calls
            ],
        },
    )


@pytest.mark.parametrize(
    "provider,model", [("deepseek", ""), ("not-a-provider", "some-model")]
)
def test_stock_audit_review_needs_a_configured_model_name(monkeypatch, provider, model):
    from gotham.application.filings.agents.stock_audit.agent import (
        run_complete_stock_audit,
    )
    from gotham.infrastructure.config import filings as config

    monkeypatch.setattr(config, "LLM_PROVIDER", provider)
    monkeypatch.setattr(config, "MODEL_NAME", model)
    llm = ScriptedChatModel([finalize({"notes": "ok"}, "finalize_stock_audit")])
    audit = run_complete_stock_audit("0000320193", target_db=_db(), chat_llm=llm)
    assert "agent_review" not in audit and llm.calls == []
