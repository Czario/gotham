"""Tests for the 4-layer concept equivalence guards (math, taxonomy, LLM verifier, opposites)."""

from __future__ import annotations

import json

from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools
from gotham.application.normalization.concept_equivalence import (
    verify_concept_equivalence,
)
from gotham.domain.concepts.line_match import (
    figures_contradict,
    is_distinct_official_tags,
)


class _StubLlm:
    def __init__(self, response: str | Exception):
        self.response = response
        self.calls: list[str] = []

    def invoke(self, prompt: str) -> str:
        self.calls.append(prompt)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _decide_tool(tools):
    return next(t for t in tools if t.name == "decide_mapping")


def test_layer1_figures_contradict_catches_missing_or_zero_comparative_figure():
    # PLTR pattern: stored Debt had $199.37M in FY2020; incoming Common Stock has $0/absent in FY2020
    assert figures_contradict(
        {"FY2021": 0.0},
        {"FY2020": 199_369_000.0},
        filing_periods={"FY2021", "FY2020"},
    )
    # Different non-zero values in shared period
    assert figures_contradict(
        {"FY2020": 50.0, "FY2021": 60.0},
        {"FY2020": 199.0},
        filing_periods={"FY2020", "FY2021"},
    )
    # Matching non-zero comparative figures (even sign-flipped) do NOT contradict
    assert (
        figures_contradict(
            {"FY2020": -199_369_000.0, "FY2021": 0.0},
            {"FY2020": 199_369_000.0},
            filing_periods={"FY2020", "FY2021"},
        )
        is None
    )


def test_layer2_is_distinct_official_tags():
    assert is_distinct_official_tags(
        "us-gaap:AccountsPayableCurrent",
        "us-gaap:AccruedLiabilitiesCurrent",
    )
    assert is_distinct_official_tags(
        "us-gaap:PaymentsToAcquireBusinessesNetOfCashAcquired",
        "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
    )
    # FASB known equivalence table is NOT treated as distinct
    assert not is_distinct_official_tags(
        "us-gaap:SalesRevenueNet",
        "us-gaap:Revenues",
    )
    # Company custom extension vs official GAAP is NOT two distinct official tags
    assert not is_distinct_official_tags(
        "pltr:CustomerDepositCurrent",
        "us-gaap:ContractWithCustomerLiabilityCurrent",
    )


def test_layer3_llm_verifier_fails_closed_unless_high_confidence_same_line():
    # Rejects same_line=false
    ok, _ = verify_concept_equivalence(
        _StubLlm(
            '{"same_line": false, "confidence": "high", "reason": "different items"}'
        ),
        statement_type="balancesheet",
        incoming_concept="us-gaap:AccountsPayableCurrent",
        incoming_label="Accounts payable",
        stored_concept="us-gaap:AccruedLiabilitiesCurrent",
        stored_label="Accrued liabilities",
    )
    assert not ok

    # Rejects medium confidence even when same_line=true
    ok, _ = verify_concept_equivalence(
        _StubLlm('{"same_line": true, "confidence": "medium", "reason": "maybe"}'),
        statement_type="balancesheet",
        incoming_concept="us-gaap:AccountsPayableCurrent",
        incoming_label="Accounts payable",
        stored_concept="us-gaap:AccruedLiabilitiesCurrent",
        stored_label="Accrued liabilities",
    )
    assert not ok

    # Rejects LLM exception / invalid JSON
    ok, _ = verify_concept_equivalence(
        _StubLlm(RuntimeError("network down")),
        statement_type="cashflow",
        incoming_concept="us-gaap:A",
        incoming_label="A",
        stored_concept="us-gaap:B",
        stored_label="B",
    )
    assert not ok

    # Approves ONLY on same_line=true + confidence=high
    ok, reason = verify_concept_equivalence(
        _StubLlm(
            '{"same_line": true, "confidence": "high", "reason": "same economic line re-tagged"}'
        ),
        statement_type="income",
        incoming_concept="us-gaap:CostOfGoodsSold",
        incoming_label="Cost of goods sold",
        stored_concept="us-gaap:CostOfRevenue",
        stored_label="Cost of revenue",
    )
    assert ok
    assert "same economic line" in reason


def test_decide_mapping_enforces_all_four_layers():
    stored = [
        {
            "concept": "us-gaap:AccruedLiabilitiesCurrent",
            "label": "Accrued liabilities",
            "path": "002.001.001.002",
            "order_key": "b",
            "_figures": {"FY2019": 120.0},
        },
        {
            "concept": "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
            "label": "Purchases of property and equipment",
            "path": "002.001",
            "order_key": "a",
            "_figures": {"FY2020": 50.0},
        },
    ]
    filing = [
        {
            "concept": "us-gaap:AccountsPayableCurrent",
            "label": "Accounts payable",
            "latest_period": "FY2021",
            "value": 80.0,
        },
        {
            "concept": "us-gaap:PaymentsToAcquireBusinessesNetOfCashAcquired",
            "label": "Acquisitions of businesses",
            "latest_period": "FY2021",
            "value": 300.0,
            "_figures": {"FY2020": 0.0, "FY2021": 300.0},
        },
    ]
    llm = _StubLlm(
        '{"same_line": false, "confidence": "high", "reason": "accounts payable != accrued liabilities"}'
    )
    proposal: dict = {}
    tools = build_unified_hierarchy_tools(
        stored,
        filing,
        proposal,
        statement_type="balancesheet",
        form_type="10-K",
        company_cik="0001321655",
        verifier_llm=llm,
    )
    decide = _decide_tool(tools)

    # Layer 1 blocks Businesses vs PP&E via comparative figure contradiction WITHOUT calling LLM
    res1 = decide.invoke(
        {
            "concept_json": json.dumps(
                {
                    "concept": "us-gaap:PaymentsToAcquireBusinessesNetOfCashAcquired",
                    "same_as": "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
                }
            )
        }
    )
    assert "contradict" in res1.lower()
    assert len(llm.calls) == 0

    # Layer 2 + Layer 3 calls the skeptical LLM verifier for AccountsPayable vs AccruedLiabilities
    res2 = decide.invoke(
        {
            "concept_json": json.dumps(
                {
                    "concept": "us-gaap:AccountsPayableCurrent",
                    "same_as": "us-gaap:AccruedLiabilitiesCurrent",
                }
            )
        }
    )
    assert "rejected by the equivalence verifier" in res2.lower()
    assert len(llm.calls) == 1
    assert "merges" not in proposal
