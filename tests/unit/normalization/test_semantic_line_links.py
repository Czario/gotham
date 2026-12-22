"""Unit tests for LLM-assisted semantic cross-cadence line linking."""

from __future__ import annotations

import json
from typing import Any

from gotham.application.normalization.semantic_line_links import (
    cross_cadence_figures_contradict,
    find_semantic_cadence_candidates,
    link_semantic_cadence_lines,
)


class _FakeLLM:
    def __init__(self, payload: dict[str, Any]):
        self.payload = payload
        self.prompts: list[str] = []

    def invoke(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return json.dumps(self.payload)


class _FakeRepo:
    def __init__(
        self,
        *,
        annual_rows: list[dict[str, Any]],
        quarterly_rows: list[dict[str, Any]],
        lines: list[dict[str, Any]],
        annual_figures: list[dict[str, Any]] | None = None,
        quarterly_figures: list[dict[str, Any]] | None = None,
    ):
        self._rows = {
            ("income", "annual"): [
                dict(r) for r in annual_rows if r["statement_type"] == "income"
            ],
            ("income", "quarterly"): [
                dict(r) for r in quarterly_rows if r["statement_type"] == "income"
            ],
            ("balancesheet", "annual"): [
                dict(r) for r in annual_rows if r["statement_type"] == "balancesheet"
            ],
            ("balancesheet", "quarterly"): [
                dict(r) for r in quarterly_rows if r["statement_type"] == "balancesheet"
            ],
            ("cashflow", "annual"): [
                dict(r) for r in annual_rows if r["statement_type"] == "cashflow"
            ],
            ("cashflow", "quarterly"): [
                dict(r) for r in quarterly_rows if r["statement_type"] == "cashflow"
            ],
        }
        self._lines = {
            stmt: [dict(d) for d in lines if d["statement_type"] == stmt]
            for stmt in ("income", "balancesheet", "cashflow")
        }
        self._figures = {
            "annual": list(annual_figures or []),
            "quarterly": list(quarterly_figures or []),
        }

    def rows(self, cik: str, statement_type: str, cadence: str) -> list[dict]:
        return [dict(r) for r in self._rows.get((statement_type, cadence), [])]

    def lines(self, cik: str, statement_type: str) -> list[dict]:
        return [dict(d) for d in self._lines.get(statement_type, [])]

    def stamp_row(self, cadence: str, row_id: Any, fields: dict) -> bool:
        return True

    def move_row(self, cadence: str, row_id: Any, fields: dict) -> None:
        for (_, cad), rows in self._rows.items():
            if cad != cadence:
                continue
            for r in rows:
                if r["_id"] == row_id:
                    r.update(fields)

    def save_lines(self, lines: list[dict]) -> None:
        for doc in lines:
            stmt = doc["statement_type"]
            bucket = self._lines[stmt]
            for idx, existing in enumerate(bucket):
                if existing["line_id"] == doc["line_id"]:
                    bucket[idx] = dict(doc)
                    break
            else:
                bucket.append(dict(doc))

    def figures(self, cik: str, cadence: str) -> list[dict]:
        return list(self._figures.get(cadence, []))


def _make_line(
    line_id: str,
    stmt: str,
    concepts: list[str],
    *,
    dimension: bool = False,
    breakdown_of: str | None = None,
    slice_val: str | None = None,
    annual_first: str | None = None,
    quarterly_first: str | None = None,
) -> dict[str, Any]:
    return {
        "line_id": line_id,
        "cik": "0001321655",
        "statement_type": stmt,
        "dimension": dimension,
        "concepts": concepts,
        "breakdown_of": breakdown_of,
        "header": None,
        "slice": slice_val,
        "hidden": {"annual": False, "quarterly": False},
        "merged_into": None,
        "first_period": {"annual": annual_first, "quarterly": quarterly_first},
    }


def test_high_confidence_semantic_match_unifies_quarterly_into_annual_line_id():
    repo = _FakeRepo(
        annual_rows=[
            {
                "_id": "a_rev",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "us-gaap:Revenues",
                "label": "Revenue",
                "path": "001",
                "line_id": "ln_rev",
            },
            {
                "_id": "a_for",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "pltr:ForeignMember",
                "label": "Foreign",
                "path": "001.001.002",
                "dimension_concept": True,
                "line_id": "ln_a_foreign",
            },
        ],
        quarterly_rows=[
            {
                "_id": "q_rev",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "us-gaap:Revenues",
                "label": "Revenue",
                "path": "001",
                "line_id": "ln_rev",
            },
            {
                "_id": "q_nonus",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "us-gaap:NonUsMember",
                "label": "Non-US",
                "path": "001.001.002",
                "dimension_concept": True,
                "line_id": "ln_q_nonus",
            },
        ],
        lines=[
            _make_line(
                "ln_rev",
                "income",
                ["us-gaap:Revenues"],
                annual_first="2020-12-31",
                quarterly_first="2020-09-30",
            ),
            _make_line(
                "ln_a_foreign",
                "income",
                ["pltr:ForeignMember"],
                dimension=True,
                breakdown_of="ln_rev",
                slice_val="geo=own:foreignmember",
                annual_first="2020-12-31",
            ),
            _make_line(
                "ln_q_nonus",
                "income",
                ["us-gaap:NonUsMember"],
                dimension=True,
                breakdown_of="ln_rev",
                slice_val="geo=us-gaap:nonusmember",
                quarterly_first="2020-09-30",
            ),
        ],
        annual_figures=[
            {
                "concept_id": "a_for",
                "reporting_period": {"fiscal_year": 2024},
                "value": 950.0,
            }
        ],
        quarterly_figures=[
            {
                "concept_id": "q_nonus",
                "reporting_period": {"fiscal_year": 2024, "quarter": 3},
                "value": 240.0,
            }
        ],
    )

    cands = find_semantic_cadence_candidates(repo, "0001321655")
    assert len(cands) == 1
    assert cands[0]["annual_line_id"] == "ln_a_foreign"

    llm = _FakeLLM(
        {
            "matches": [
                {
                    "annual_line_id": "ln_a_foreign",
                    "quarterly_line_id": "ln_q_nonus",
                    "confidence": "high",
                    "reason": "Both represent non-US / foreign geographic revenue under Revenue.",
                }
            ]
        }
    )
    linked = link_semantic_cadence_lines(repo, "0001321655", llm=llm)
    assert linked == 1

    q_rows = {r["_id"]: r for r in repo.rows("0001321655", "income", "quarterly")}
    assert q_rows["q_nonus"]["line_id"] == "ln_a_foreign"

    lines = {d["line_id"]: d for d in repo.lines("0001321655", "income")}
    assert lines["ln_q_nonus"]["merged_into"]["line_id"] == "ln_a_foreign"
    assert lines["ln_q_nonus"]["merged_into"]["by"] == "load"
    assert set(lines["ln_a_foreign"]["concepts"]) == {
        "pltr:ForeignMember",
        "us-gaap:NonUsMember",
    }
    assert lines["ln_a_foreign"]["first_period"] == {
        "annual": "2020-12-31",
        "quarterly": "2020-09-30",
    }


def test_single_cadence_only_lines_stay_separate_when_not_high_confidence():
    repo = _FakeRepo(
        annual_rows=[
            {
                "_id": "a_tax",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic",
                "label": "Domestic income before income taxes",
                "path": "008.001",
                "line_id": "ln_a_dom_tax",
            }
        ],
        quarterly_rows=[
            {
                "_id": "q_tax",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "us-gaap:IncomeTaxExpenseBenefit",
                "label": "Provision for income taxes",
                "path": "009",
                "line_id": "ln_q_tax",
            }
        ],
        lines=[
            _make_line(
                "ln_a_dom_tax",
                "income",
                ["us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic"],
                annual_first="2020-12-31",
            ),
            _make_line(
                "ln_q_tax",
                "income",
                ["us-gaap:IncomeTaxExpenseBenefit"],
                quarterly_first="2020-09-30",
            ),
        ],
    )

    llm = _FakeLLM(
        {
            "matches": [
                {
                    "annual_line_id": "ln_a_dom_tax",
                    "quarterly_line_id": "ln_q_tax",
                    "confidence": "low",
                    "reason": "Pre-tax domestic income footnote vs total tax expense.",
                }
            ]
        }
    )
    assert link_semantic_cadence_lines(repo, "0001321655", llm=llm) == 0
    q_rows = {r["_id"]: r for r in repo.rows("0001321655", "income", "quarterly")}
    assert q_rows["q_tax"]["line_id"] == "ln_q_tax"


def test_deterministic_guards_reject_incompatible_and_non_bijective_llm_outputs():
    repo = _FakeRepo(
        annual_rows=[
            {
                "_id": "a_debt",
                "cik": "0001321655",
                "statement_type": "cashflow",
                "concept": "us-gaap:ProceedsFromDebtNetOfIssuanceCosts",
                "label": "Proceeds from issuance of debt, net of issuance costs",
                "path": "003.001",
                "line_id": "ln_a_debt",
            },
            {
                "_id": "a_other1",
                "cik": "0001321655",
                "statement_type": "cashflow",
                "concept": "pltr:OperatingCashAdjustmentOne",
                "label": "Operating cash adjustment A",
                "path": "001.010",
                "line_id": "ln_a_adj1",
            },
            {
                "_id": "a_other2",
                "cik": "0001321655",
                "statement_type": "cashflow",
                "concept": "pltr:OperatingCashAdjustmentTwo",
                "label": "Operating cash adjustment B",
                "path": "001.011",
                "line_id": "ln_a_adj2",
            },
        ],
        quarterly_rows=[
            {
                "_id": "q_stock",
                "cik": "0001321655",
                "statement_type": "cashflow",
                "concept": "us-gaap:ProceedsFromIssuanceOfCommonStock",
                "label": "Proceeds from issuance of common stock, net of issuance costs",
                "path": "003.001",
                "line_id": "ln_q_stock",
            },
            {
                "_id": "q_other",
                "cik": "0001321655",
                "statement_type": "cashflow",
                "concept": "pltr:OperatingCashAdjustmentQuarterly",
                "label": "Operating cash adjustment",
                "path": "001.010",
                "line_id": "ln_q_adj",
            },
        ],
        lines=[
            _make_line(
                "ln_a_debt",
                "cashflow",
                ["us-gaap:ProceedsFromDebtNetOfIssuanceCosts"],
                annual_first="2020-12-31",
            ),
            _make_line(
                "ln_q_stock",
                "cashflow",
                ["us-gaap:ProceedsFromIssuanceOfCommonStock"],
                quarterly_first="2021-03-31",
            ),
            _make_line(
                "ln_a_adj1",
                "cashflow",
                ["pltr:OperatingCashAdjustmentOne"],
                annual_first="2020-12-31",
            ),
            _make_line(
                "ln_a_adj2",
                "cashflow",
                ["pltr:OperatingCashAdjustmentTwo"],
                annual_first="2020-12-31",
            ),
            _make_line(
                "ln_q_adj",
                "cashflow",
                ["pltr:OperatingCashAdjustmentQuarterly"],
                quarterly_first="2021-03-31",
            ),
        ],
    )

    # 1) Debt vs Common Stock must never be paired as candidates
    cands = find_semantic_cadence_candidates(repo, "0001321655")
    debt_q_ids = {
        qc["quarterly_line_id"]
        for c in cands
        if c["annual_line_id"] == "ln_a_debt"
        for qc in c["quarterly_candidates"]
    }
    assert "ln_q_stock" not in debt_q_ids

    # 2) Even if a buggy LLM hallucinates both Debt->Stock AND a 2-to-1 match onto ln_q_adj,
    # deterministic bijection + candidate guards reject all of them.
    llm = _FakeLLM(
        {
            "matches": [
                {
                    "annual_line_id": "ln_a_debt",
                    "quarterly_line_id": "ln_q_stock",
                    "confidence": "high",
                    "reason": "hallucinated incompatible pair",
                },
                {
                    "annual_line_id": "ln_a_adj1",
                    "quarterly_line_id": "ln_q_adj",
                    "confidence": "high",
                    "reason": "ambiguous 1",
                },
                {
                    "annual_line_id": "ln_a_adj2",
                    "quarterly_line_id": "ln_q_adj",
                    "confidence": "high",
                    "reason": "ambiguous 2",
                },
            ]
        }
    )
    assert link_semantic_cadence_lines(repo, "0001321655", llm=llm) == 0


def test_zero_shared_word_synonyms_are_matched_and_return_unified_out():
    repo = _FakeRepo(
        annual_rows=[
            {
                "_id": "a_restruct",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "pltr:WorkforceReductionCharges",
                "label": "Workforce reduction charges",
                "path": "004.003",
                "line_id": "ln_a_restruct",
            }
        ],
        quarterly_rows=[
            {
                "_id": "q_sev",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "pltr:SeveranceAndTerminationBenefits",
                "label": "Severance and termination benefits",
                "path": "004.003",
                "line_id": "ln_q_sev",
            }
        ],
        lines=[
            _make_line(
                "ln_a_restruct",
                "income",
                ["pltr:WorkforceReductionCharges"],
                annual_first="2024-12-31",
            ),
            _make_line(
                "ln_q_sev",
                "income",
                ["pltr:SeveranceAndTerminationBenefits"],
                quarterly_first="2024-03-31",
            ),
        ],
        annual_figures=[
            {
                "concept_id": "a_restruct",
                "reporting_period": {"fiscal_year": 2024},
                "value": 40.0,
            }
        ],
        quarterly_figures=[
            {
                "concept_id": "q_sev",
                "reporting_period": {"fiscal_year": 2024, "quarter": 1},
                "value": 10.0,
            },
            {
                "concept_id": "q_sev",
                "reporting_period": {"fiscal_year": 2024, "quarter": 2},
                "value": 12.0,
            },
            {
                "concept_id": "q_sev",
                "reporting_period": {"fiscal_year": 2024, "quarter": 3},
                "value": 8.0,
            },
        ],
    )

    cands = find_semantic_cadence_candidates(repo, "0001321655")
    assert len(cands) == 1
    llm = _FakeLLM(
        {
            "matches": [
                {
                    "annual_line_id": "ln_a_restruct",
                    "quarterly_line_id": "ln_q_sev",
                    "confidence": "high",
                    "reason": "Exact same restructuring/severance expense line under different wording.",
                }
            ]
        }
    )
    unified: list[str] = []
    assert (
        link_semantic_cadence_lines(repo, "0001321655", llm=llm, unified_out=unified)
        == 1
    )
    assert unified == ["ln_a_restruct"]


def test_cross_cadence_figures_contradict_blocks_mismatched_numbers():
    # Balance sheet same-date FY vs filed Q4 mismatch
    assert (
        cross_cadence_figures_contradict(
            "balancesheet",
            {2024: 5000.0},
            {2024: {3: 4800.0, 4: 1200.0}},
        )
        is not None
    )
    # Balance sheet matching FY vs Q4 passes
    assert (
        cross_cadence_figures_contradict(
            "balancesheet",
            {2024: 5000.0},
            {2024: {3: 4800.0, 4: 5000.0}},
        )
        is None
    )
    # Income / cashflow 4-quarter sum mismatch
    assert (
        cross_cadence_figures_contradict(
            "income",
            {2024: 1000.0},
            {2024: {1: 100.0, 2: 100.0, 3: 100.0, 4: 100.0}},
            aconcept="co:Turnover",
            qconcept="co:Sales",
        )
        is not None
    )
    # Monotonic partial-quarter overflow (Q1+Q2+Q3 = 3000 vs FY = 50)
    assert (
        cross_cadence_figures_contradict(
            "cashflow",
            {2024: 50.0},
            {2024: {1: 1000.0, 2: 1000.0, 3: 1000.0}},
            aconcept="co:CapexItemA",
            qconcept="co:CapexItemB",
        )
        is not None
    )
    # Signed gain/loss swing line is NOT blocked when Q1-Q3 > FY (Q4 can reverse)
    assert (
        cross_cadence_figures_contradict(
            "income",
            {2024: 10.0},
            {2024: {1: 500.0, 2: 600.0, 3: 400.0}},
            aconcept="co:MarketableSecuritiesGainLoss",
            qconcept="co:InvestmentGainLoss",
        )
        is None
    )


def test_not_same_line_review_cache_prevents_repeat_llm_calls():
    repo = _FakeRepo(
        annual_rows=[
            {
                "_id": "a_only",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "pltr:AnnualFootnoteItem",
                "label": "Annual footnote item",
                "path": "007.001",
                "line_id": "ln_a_only",
            }
        ],
        quarterly_rows=[
            {
                "_id": "q_only",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": "pltr:QuarterlyInterimItem",
                "label": "Quarterly interim item",
                "path": "007.002",
                "line_id": "ln_q_only",
            }
        ],
        lines=[
            _make_line("ln_a_only", "income", ["pltr:AnnualFootnoteItem"]),
            _make_line("ln_q_only", "income", ["pltr:QuarterlyInterimItem"]),
        ],
    )

    llm = _FakeLLM({"matches": []})
    assert link_semantic_cadence_lines(repo, "0001321655", llm=llm) == 0
    assert len(llm.prompts) == 1

    # Second run makes ZERO LLM calls because the rejected pair is cached in not_same_line
    assert find_semantic_cadence_candidates(repo, "0001321655") == []
    assert link_semantic_cadence_lines(repo, "0001321655", llm=llm) == 0
    assert len(llm.prompts) == 1

    # If a future filing adds a new tag to ln_q_only, the pair becomes eligible again
    qline = next(
        d for d in repo.lines("0001321655", "income") if d["line_id"] == "ln_q_only"
    )
    qline["concepts"] = ["pltr:QuarterlyInterimItem", "pltr:AnnualFootnoteItemRenamed"]
    repo.save_lines([qline])
    assert len(find_semantic_cadence_candidates(repo, "0001321655")) == 1
