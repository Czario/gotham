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


class _ScriptedLLM:
    """Answers each prompt with ``reply(prompt)``; an exception is raised."""

    def __init__(self, reply):
        self.reply = reply
        self.prompts: list[str] = []

    def invoke(self, prompt: str) -> str:
        self.prompts.append(prompt)
        out = self.reply(prompt)
        return out if isinstance(out, str) else json.dumps(out)


def _many(annual: int, quarterly: int) -> _FakeRepo:
    """One slot with lines of custom tags that share no name."""

    def rows(kind: str, n: int) -> list[dict[str, Any]]:
        return [
            {
                "_id": f"{kind}{i}",
                "cik": "0001321655",
                "statement_type": "income",
                "concept": f"co:{kind.upper()}item{i}x",
                "label": f"{kind} line {i}",
                "path": f"{i:03d}",
                "line_id": f"ln_{kind}{i}",
            }
            for i in range(n)
        ]

    a, q = rows("a", annual), rows("q", quarterly)
    return _FakeRepo(
        annual_rows=a,
        quarterly_rows=q,
        lines=[_make_line(r["line_id"], "income", [r["concept"]]) for r in a + q],
    )


def _match(*pairs: tuple[str, str]) -> dict[str, Any]:
    return {
        "matches": [
            {"annual_line_id": a, "quarterly_line_id": q, "confidence": "high"}
            for a, q in pairs
        ]
    }


def _pairs_in(prompt: str) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for line in prompt.splitlines():
        if line.startswith('{"statement_type"'):
            block = json.loads(line)
            pairs |= {
                (a["annual_line_id"], q["quarterly_line_id"])
                for a in block["annual_rows"]
                for q in block["quarterly_rows"]
            }
    return pairs


def test_a_row_is_sent_once_and_not_once_per_pair():
    repo, llm = _many(30, 30), _ScriptedLLM(lambda p: {"matches": []})
    link_semantic_cadence_lines(repo, "0001321655", llm=llm)
    assert len(llm.prompts) == 1
    assert llm.prompts[0].count("q line 7") == 1


def test_large_companies_are_asked_in_bounded_batches_that_cover_every_pair_once():
    repo, llm = _many(12, 9), _ScriptedLLM(lambda p: {"matches": []})
    link_semantic_cadence_lines(repo, "0001321655", llm=llm, max_batch_chars=900)
    assert len(llm.prompts) > 3
    asked = [_pairs_in(p) for p in llm.prompts]
    assert sum(len(a) for a in asked) == 12 * 9
    assert len(set().union(*asked)) == 12 * 9
    for prompt in llm.prompts:
        rows = [ln for ln in prompt.splitlines() if ln.startswith('{"statement_type"')]
        assert sum(map(len, rows)) <= 900
    assert find_semantic_cadence_candidates(repo, "0001321655") == []


def test_a_failed_batch_is_reported_and_only_it_is_asked_again(caplog):
    def reply(prompt):
        if len(llm.prompts) == 2:
            raise RuntimeError("provider is down")
        return {"matches": []}

    repo, llm = _many(6, 6), _ScriptedLLM(reply)
    stats: dict[str, int] = {}
    link_semantic_cadence_lines(
        repo, "0001321655", llm=llm, stats_out=stats, max_batch_chars=900
    )
    assert stats == {"semantic_failed_batches": 1}
    assert "provider is down" in caplog.text
    failed = _pairs_in(llm.prompts[1])
    left = {
        (g["annual_line_id"], c["quarterly_line_id"])
        for g in find_semantic_cadence_candidates(repo, "0001321655")
        for c in g["quarterly_candidates"]
    }
    assert left == failed


def test_a_model_that_is_down_is_not_asked_for_every_batch():
    def reply(prompt):
        raise RuntimeError("provider is down")

    repo, llm = _many(12, 9), _ScriptedLLM(reply)
    stats: dict[str, int] = {}
    assert (
        link_semantic_cadence_lines(
            repo, "0001321655", llm=llm, stats_out=stats, max_batch_chars=900
        )
        == 0
    )
    assert len(llm.prompts) == 2 and stats["semantic_failed_batches"] > 2


def test_an_answer_without_matches_is_a_failure_and_not_a_review():
    for answer in ('{"result": "ok"}', "[]", "no JSON", '{"matches": "none"}'):
        repo, llm = _many(1, 1), _ScriptedLLM(lambda p, answer=answer: answer)
        stats: dict[str, int] = {}
        link_semantic_cadence_lines(repo, "0001321655", llm=llm, stats_out=stats)
        assert stats == {"semantic_failed_batches": 1}
        assert find_semantic_cadence_candidates(repo, "0001321655")


def test_two_matches_for_one_line_link_nothing_and_are_asked_once():
    repo = _many(1, 2)
    llm = _ScriptedLLM(lambda p: _match(("ln_a0", "ln_q0"), ("ln_a0", "ln_q1")))
    stats: dict[str, int] = {}
    for _ in range(3):
        assert (
            link_semantic_cadence_lines(repo, "0001321655", llm=llm, stats_out=stats)
            == 0
        )
    assert len(llm.prompts) == 1 and stats == {"semantic_ambiguous": 2}


def test_one_line_matched_in_two_batches_is_ambiguous_too():
    def reply(prompt):
        return _match(*[p for p in _pairs_in(prompt) if p[1] == "ln_q0"])

    repo, llm = _many(8, 1), _ScriptedLLM(reply)
    stats: dict[str, int] = {}
    linked = link_semantic_cadence_lines(
        repo, "0001321655", llm=llm, stats_out=stats, max_batch_chars=500
    )
    assert len(llm.prompts) > 1
    assert linked == 0 and stats == {"semantic_ambiguous": 8}


def test_a_match_named_twice_in_one_answer_is_one_match():
    repo = _many(1, 1)
    llm = _ScriptedLLM(lambda p: _match(("ln_a0", "ln_q0"), ("ln_a0", "ln_q0")))
    assert link_semantic_cadence_lines(repo, "0001321655", llm=llm) == 1


def test_labels_are_framed_as_data_and_not_as_instructions():
    from gotham.harness.context.untrusted import START_MARKER, UNTRUSTED_RULE

    repo, llm = _many(1, 1), _ScriptedLLM(lambda p: {"matches": []})
    link_semantic_cadence_lines(repo, "0001321655", llm=llm)
    prompt = llm.prompts[0]
    assert UNTRUSTED_RULE in prompt
    assert prompt.rindex(START_MARKER) < prompt.index("a line 0")
