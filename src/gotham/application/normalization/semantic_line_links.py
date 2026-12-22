"""LLM-assisted semantic linking of annual-only and quarterly-only ``company_lines``.

Most lines share an exact or FASB-equivalent XBRL tag across 10-K and 10-Q and are
linked deterministically by ``plan_lines`` / ``reconcile_cadence_lines``. Many other
lines genuinely exist in only ONE cadence (annual-only 10-K footnote disclosures, or
quarterly-only interim items) and MUST keep their own single-cadence ``line_id``.

This module handles the semantic middle ground without relying on string/word overlap:
1. Groups remaining unlinked ``annual_only`` and ``quarterly_only`` lines by structural
   slot ``(statement_type, dimension, surviving_breakdown_of)``.
2. Pre-filters pairs using deterministic accounting and figure-math impossibility gates
   (distinct official GAAP tags, distinct net-income measures, incompatible concept
   opposites, and cross-cadence fiscal-year figure contradictions) plus a persistent
   ``not_same_line`` review cache on ``company_lines`` so reviewed non-matches never
   re-trigger LLM calls on repeat runs.
3. Asks a skeptical LLM in batches of bounded size (each row once per batch, D-249) and
   re-verifies every ``confidence == "high"`` pair deterministically + enforces strict
   1-to-1 bijection across all batches before unifying ``quarterly_line_id`` into
   ``annual_line_id``.

A batch without a usable answer is logged, reported to the caller and asked again at the
next load. Every other pair is asked once.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional, cast

from gotham.application.normalization.runtime import CompanyLinesRepo, runtime
from gotham.domain.concepts.canonical import are_distinct_net_income
from gotham.domain.concepts.line_match import (
    are_incompatible_concepts,
    is_distinct_official_tags,
)
from gotham.domain.concepts.line_survivors import build_survivor_map, survivor
from gotham.harness.context.untrusted import UNTRUSTED_RULE, frame_untrusted
from gotham.harness.models.llm_json import parse_llm_json

logger = logging.getLogger(__name__)

__all__ = [
    "cross_cadence_figures_contradict",
    "find_semantic_cadence_candidates",
    "link_semantic_cadence_lines",
]

_STATEMENT_TYPES = ("income", "balancesheet", "cashflow")
#: size of the rows in one prompt, in characters (about 15,000 tokens)
_MAX_BATCH_CHARS = 60_000
#: after this many batches in a row without an answer the model is taken to be down
_MAX_FAILURES_IN_A_ROW = 2
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
# Lines containing these words can swing positive/negative across quarters (e.g. Q4
# reversal offsetting Q1-Q3), so 3-quarter monotonic overflow does not apply to them.
_SIGNED_SWING_TOKENS = frozenset(
    {
        "gain",
        "gains",
        "loss",
        "losses",
        "change",
        "changes",
        "tax",
        "taxes",
        "income",
        "other",
        "adjustment",
        "adjustments",
        "reclassification",
        "impairment",
        "interest",
        "foreign",
        "exchange",
        "currency",
        "derivative",
        "derivatives",
        "fair",
        "unrealized",
        "realized",
        "deferred",
    }
)


def _close(a: float, b: float, *, rel_tol: float = 0.05, abs_tol: float = 5.0) -> bool:
    diff = abs(a - b)
    if diff <= abs_tol:
        return True
    scale = max(abs(a), abs(b))
    return scale > 0 and (diff / scale) <= rel_tol


def _is_swing_line(concept: str, label: str) -> bool:
    local = str(concept or "").rpartition(":")[2]
    words = {w.lower() for w in _WORD.findall(f"{local} {label or ''}")}
    return bool(words & _SIGNED_SWING_TOKENS)


def _collect_annual_by_year(values: list[dict], concept_id: Any) -> dict[int, float]:
    out: dict[int, float] = {}
    for doc in values:
        owner_id = (
            doc.get("dimensional_concept_id") or doc.get("concept_id")
            if doc.get("dimension_value")
            else doc.get("concept_id")
        )
        if owner_id != concept_id and doc.get("dimensional_concept_id") != concept_id:
            continue
        rp = doc.get("reporting_period") or {}
        fy = rp.get("fiscal_year")
        val = doc.get("value")
        if (
            not isinstance(fy, int)
            or isinstance(fy, bool)
            or not isinstance(val, (int, float))
            or isinstance(val, bool)
        ):
            continue
        out[fy] = float(val)
    return out


def _collect_quarterly_by_year(
    values: list[dict], concept_id: Any
) -> tuple[dict[int, dict[int, float]], dict[int, dict[int, float]]]:
    """Return ``(filed_by_year, all_by_year)`` mapping ``{fy: {quarter: value}}``."""
    filed: dict[int, dict[int, float]] = {}
    all_q: dict[int, dict[int, float]] = {}
    for doc in values:
        owner_id = (
            doc.get("dimensional_concept_id") or doc.get("concept_id")
            if doc.get("dimension_value")
            else doc.get("concept_id")
        )
        if owner_id != concept_id and doc.get("dimensional_concept_id") != concept_id:
            continue
        rp = doc.get("reporting_period") or {}
        fy = rp.get("fiscal_year")
        q = rp.get("quarter")
        val = doc.get("value")
        if (
            not isinstance(fy, int)
            or isinstance(fy, bool)
            or q not in (1, 2, 3, 4)
            or not isinstance(val, (int, float))
            or isinstance(val, bool)
        ):
            continue
        fval = float(val)
        all_q.setdefault(fy, {})[int(q)] = fval
        if not doc.get("calculated") and doc.get("source") != "auto_q4_from_annual":
            filed.setdefault(fy, {})[int(q)] = fval
    return filed, all_q


def _format_annual_prompt_figures(by_year: Mapping[int, float]) -> dict[str, float]:
    items = sorted(by_year.items())[-4:]
    return {f"FY{fy}": val for fy, val in items}


def _format_quarterly_prompt_figures(
    by_year: Mapping[int, Mapping[int, float]],
) -> dict[str, float]:
    flat = [
        (fy, q, val)
        for fy, qmap in sorted(by_year.items())
        for q, val in sorted(qmap.items())
    ]
    return {f"FY{fy}-Q{q}": val for fy, q, val in flat[-4:]}


def cross_cadence_figures_contradict(
    statement_type: str,
    annual_by_year: Mapping[int, float],
    quarterly_filed_by_year: Mapping[int, Mapping[int, float]],
    *,
    aconcept: str = "",
    alabel: str = "",
    qconcept: str = "",
    qlabel: str = "",
) -> Optional[str]:
    """Return a contradiction reason if overlapping fiscal-year figures rule out
    two lines being the same economic item across Annual and Quarterly, else ``None``.
    """
    shared_years = sorted(set(annual_by_year) & set(quarterly_filed_by_year))
    if not shared_years:
        return None

    if statement_type == "balancesheet":
        for fy in shared_years:
            qmap = quarterly_filed_by_year[fy]
            if 4 in qmap:
                a_val = annual_by_year[fy]
                q4_val = qmap[4]
                if not _close(abs(a_val), abs(q4_val), rel_tol=0.05, abs_tol=5.0):
                    return f"FY{fy} balance sheet year-end ({a_val}) != filed Q4 ({q4_val})"
        return None

    # Flow statements: income and cashflow
    swing = _is_swing_line(aconcept, alabel) or _is_swing_line(qconcept, qlabel)
    all_q_vals = [
        v for qmap in quarterly_filed_by_year.values() for v in qmap.values() if v != 0
    ]
    single_sign_quarters = bool(all_q_vals) and (
        all(v > 0 for v in all_q_vals) or all(v < 0 for v in all_q_vals)
    )

    for fy in shared_years:
        a_val = annual_by_year[fy]
        qmap = quarterly_filed_by_year[fy]
        # 1) All 4 quarters directly filed: sum(Q1..Q4) must match FY (up to sign flip)
        if all(q in qmap for q in (1, 2, 3, 4)):
            q_sum = sum(qmap[q] for q in (1, 2, 3, 4))
            if not (
                _close(a_val, q_sum, rel_tol=0.05, abs_tol=5.0)
                or _close(a_val, -q_sum, rel_tol=0.05, abs_tol=5.0)
            ):
                return f"FY{fy} 4-quarter sum ({q_sum}) != annual ({a_val})"

        # 2) Non-swing, single-sign flow line where partial quarters already wildly exceed FY
        if not swing and single_sign_quarters:
            q123 = [qmap[q] for q in (1, 2, 3) if q in qmap and qmap[q] != 0]
            if len(q123) >= 2:
                partial_abs = abs(sum(q123))
                if partial_abs > max(abs(a_val) * 2.0, 1000.0):
                    return (
                        f"FY{fy} partial quarters ({sum(q123)}) exceed annual ({a_val})"
                    )
    return None


def _review_pair_key(
    qlid: str,
    aline: Mapping[str, Any],
    qline: Mapping[str, Any],
    aconcept: str,
    qconcept: str,
) -> str:
    a_tags = ",".join(
        sorted({aconcept, *(str(c) for c in (aline.get("concepts") or []) if c)})
    )
    q_tags = ",".join(
        sorted({qconcept, *(str(c) for c in (qline.get("concepts") or []) if c)})
    )
    return f"{qlid}|{a_tags}|{q_tags}"


def _owner_slot(
    line_map: Mapping[str, Mapping[str, Any]],
    smap: Mapping[str, str],
    lid: str,
) -> tuple[bool, Optional[str]]:
    ln = line_map[lid]
    bo = ln.get("breakdown_of")
    return (bool(ln.get("dimension")), survivor(smap, str(bo)) if bo else None)


def find_semantic_cadence_candidates(
    repo: CompanyLinesRepo, cik: str
) -> list[dict[str, Any]]:
    """Find unreviewed ``(annual_only, quarterly_only)`` candidate groups per structural
    slot without requiring English word overlap.
    """
    figures_fn = cast(
        Optional[Callable[[str, str], Iterable[dict[str, Any]]]],
        getattr(repo, "all_figures", None) or getattr(repo, "figures", None),
    )
    a_values = list(figures_fn(cik, "annual")) if figures_fn is not None else []
    q_values = list(figures_fn(cik, "quarterly")) if figures_fn is not None else []

    groups: list[dict[str, Any]] = []
    for stmt in _STATEMENT_TYPES:
        line_docs = [d for d in repo.lines(cik, stmt) if d.get("line_id")]
        if not line_docs:
            continue
        line_map = {str(d["line_id"]): dict(d) for d in line_docs}
        smap = build_survivor_map(line_map.values())

        a_rows = [
            r
            for r in repo.rows(cik, stmt, "annual")
            if r.get("line_id")
            and not r.get("abstract")
            and not str(r.get("concept") or "").startswith(("custom:", "system:"))
        ]
        q_rows = [
            r
            for r in repo.rows(cik, stmt, "quarterly")
            if r.get("line_id")
            and not r.get("abstract")
            and not str(r.get("concept") or "").startswith(("custom:", "system:"))
        ]

        a_by_lid: dict[str, list[dict]] = {}
        for r in a_rows:
            a_by_lid.setdefault(survivor(smap, str(r["line_id"])), []).append(r)
        q_by_lid: dict[str, list[dict]] = {}
        for r in q_rows:
            q_by_lid.setdefault(survivor(smap, str(r["line_id"])), []).append(r)

        a_only = [
            lid
            for lid, rs in a_by_lid.items()
            if len(rs) == 1 and lid not in q_by_lid and lid in line_map
        ]
        q_only = [
            lid
            for lid, rs in q_by_lid.items()
            if len(rs) == 1 and lid not in a_by_lid and lid in line_map
        ]
        if not a_only or not q_only:
            continue

        a_figs_cache = {
            alid: _collect_annual_by_year(a_values, a_by_lid[alid][0]["_id"])
            for alid in a_only
        }
        q_figs_cache = {
            qlid: _collect_quarterly_by_year(q_values, q_by_lid[qlid][0]["_id"])
            for qlid in q_only
        }

        for alid in a_only:
            arow = a_by_lid[alid][0]
            aline = line_map[alid]
            aslot = _owner_slot(line_map, smap, alid)
            aconcept = str(arow.get("concept") or "")
            alabel = str(arow.get("label") or "")
            reviewed = set(str(x) for x in (aline.get("not_same_line") or []))
            a_by_yr = a_figs_cache[alid]

            q_cands: list[dict[str, Any]] = []
            for qlid in q_only:
                if _owner_slot(line_map, smap, qlid) != aslot:
                    continue
                qrow = q_by_lid[qlid][0]
                qline = line_map[qlid]
                qconcept = str(qrow.get("concept") or "")
                qlabel = str(qrow.get("label") or "")
                pkey = _review_pair_key(qlid, aline, qline, aconcept, qconcept)
                if pkey in reviewed:
                    continue
                if are_distinct_net_income(aconcept, qconcept):
                    continue
                if not aslot[0] and is_distinct_official_tags(aconcept, qconcept):
                    continue
                if are_incompatible_concepts(aconcept, qconcept, alabel, qlabel):
                    continue
                q_filed_yr, q_all_yr = q_figs_cache[qlid]
                if cross_cadence_figures_contradict(
                    stmt,
                    a_by_yr,
                    q_filed_yr,
                    aconcept=aconcept,
                    alabel=alabel,
                    qconcept=qconcept,
                    qlabel=qlabel,
                ):
                    continue
                q_cands.append(
                    {
                        "quarterly_line_id": qlid,
                        "quarterly_row_id": qrow["_id"],
                        "pair_key": pkey,
                        "concept": qconcept,
                        "label": qlabel,
                        "path": str(qrow.get("path") or ""),
                        "slice": qline.get("slice"),
                        "filed_by_year": q_filed_yr,
                        "figures": _format_quarterly_prompt_figures(q_all_yr),
                    }
                )
            if q_cands:
                groups.append(
                    {
                        "statement_type": stmt,
                        "dimension": aslot[0],
                        "breakdown_of": aslot[1],
                        "annual_line_id": alid,
                        "annual_by_year": a_by_yr,
                        "annual": {
                            "concept": aconcept,
                            "label": alabel,
                            "path": str(arow.get("path") or ""),
                            "slice": aline.get("slice"),
                            "figures": _format_annual_prompt_figures(a_by_yr),
                        },
                        "quarterly_candidates": q_cands,
                    }
                )
    return groups


def _default_llm() -> Any:
    try:
        return runtime().build_llm(format_json=True)
    except Exception:  # noqa: BLE001 - optional when no LLM runtime is configured
        return None


_TASK = """\
You are a strict CPA reviewing unlinked Annual (10-K) vs Quarterly (10-Q) rows of ONE
company's financial statements. Each group below is one place in a statement: compare
its annual rows with its quarterly rows, never with those of another group.

Rules:
- Many rows genuinely exist ONLY in 10-K (annual-only footnotes/breakdowns) or ONLY in
  10-Q (interim-only items). DEFAULT is NOT to match them.
- Only match an annual_line_id to a quarterly_line_id with confidence='high' when BOTH
  represent the EXACT SAME economic line item (including true synonyms with different
  wording, e.g. 'Turnover' vs 'Sales', 'Workforce reduction' vs 'Severance', or 'Foreign'
  vs 'Non-US' under the same parent breakdown) AND their figures/scale are economically
  consistent.
- Never match two different financial instruments, different assets/liabilities, or a
  sub-component to a total.
- A row matches at most one row of the other kind.

Return ONLY JSON: {"matches": [{"annual_line_id": "...", "quarterly_line_id": "...",
"confidence": "high" | "medium" | "low", "reason": "<short sentence>"}]}
"""

_Pair = tuple[str, str]


class _Block:
    """Annual and quarterly rows of one slot, with the pairs still to be judged."""

    def __init__(
        self,
        slot: Mapping[str, Any],
        annual: Mapping[str, dict[str, Any]],
        quarterly: Mapping[str, dict[str, Any]],
        pairs: Iterable[_Pair],
    ):
        self.slot = slot
        self.pairs = [(a, q) for a, q in pairs if a in annual and q in quarterly]
        a_open = {a for a, _ in self.pairs}
        q_open = {q for _, q in self.pairs}
        self.annual = {i: row for i, row in annual.items() if i in a_open}
        self.quarterly = {i: row for i, row in quarterly.items() if i in q_open}
        self.text = json.dumps(
            {
                **slot,
                "annual_rows": list(self.annual.values()),
                "quarterly_rows": list(self.quarterly.values()),
            },
            separators=(",", ":"),
        )

    def split(self, max_chars: int) -> list["_Block"]:
        """This block, or smaller ones that together hold every pair once."""
        if not self.pairs:
            return []
        if len(self.text) <= max_chars or len(self.pairs) == 1:
            return [self]
        halve_annual = len(self.annual) >= len(self.quarterly)
        ids = list(self.annual if halve_annual else self.quarterly)
        parts: list[_Block] = []
        for half in (ids[: len(ids) // 2], ids[len(ids) // 2 :]):
            kept = set(half)
            pairs = [p for p in self.pairs if p[0 if halve_annual else 1] in kept]
            parts += _Block(self.slot, self.annual, self.quarterly, pairs).split(
                max_chars
            )
        return parts


def _batches(candidates: list[dict[str, Any]], max_chars: int) -> list[list[_Block]]:
    """The candidate pairs as prompts of at most *max_chars*, each pair in one of them."""
    slots: dict[tuple, tuple[dict, dict, dict, list[_Pair]]] = {}
    for g in candidates:
        key = (g["statement_type"], g["dimension"], g["breakdown_of"])
        slot, annual, quarterly, pairs = slots.setdefault(
            key,
            (
                {
                    "statement_type": g["statement_type"],
                    "is_breakdown": g["dimension"],
                    "breakdown_of_line_id": g["breakdown_of"],
                },
                {},
                {},
                [],
            ),
        )
        alid = g["annual_line_id"]
        annual[alid] = {"annual_line_id": alid, **g["annual"]}
        for qc in g["quarterly_candidates"]:
            qlid = qc["quarterly_line_id"]
            quarterly[qlid] = {
                k: v
                for k, v in qc.items()
                if k not in ("quarterly_row_id", "pair_key", "filed_by_year")
            }
            pairs.append((alid, qlid))

    batches: list[list[_Block]] = []
    size = 0
    for slot, annual, quarterly, pairs in slots.values():
        for block in _Block(slot, annual, quarterly, pairs).split(max_chars):
            if not batches or size + len(block.text) > max_chars:
                batches.append([])
                size = 0
            batches[-1].append(block)
            size += len(block.text)
    return batches


def _ask(verifier: Any, batch: list[_Block]) -> list[Any]:
    """The matches the model names for one batch; raises without a usable answer."""
    rows = "\n".join(block.text for block in batch)
    raw = verifier.invoke(
        "\n\n".join(
            (_TASK, UNTRUSTED_RULE, frame_untrusted(rows, source="company filings"))
        )
    )
    text = raw if isinstance(raw, str) else str(getattr(raw, "content", raw))
    parsed = parse_llm_json(text, fences="regex", object_slice="none")
    matches = parsed.get("matches") if isinstance(parsed, Mapping) else None
    if not isinstance(matches, list):
        raise ValueError("the answer has no list of matches")
    return matches


def _ask_all(
    verifier: Any, batches: list[list[_Block]], cik: str
) -> tuple[list[tuple[Any, set[_Pair]]], set[_Pair], int]:
    """``(match, pairs of its batch)`` for every match, the pairs that were judged, and
    how many batches got no answer."""
    matches: list[tuple[Any, set[_Pair]]] = []
    judged: set[_Pair] = set()
    failed = in_a_row = 0
    for number, batch in enumerate(batches, 1):
        try:
            answer = _ask(verifier, batch)
        except Exception as exc:  # noqa: BLE001 - fail closed: nothing is linked
            failed += 1
            in_a_row += 1
            logger.warning(
                "semantic line links for %s: no answer for batch %d of %d: %s",
                cik,
                number,
                len(batches),
                exc,
            )
            if in_a_row >= _MAX_FAILURES_IN_A_ROW and number < len(batches):
                failed += len(batches) - number
                logger.warning(
                    "semantic line links for %s: the other %d batch(es) are left for "
                    "the next load",
                    cik,
                    len(batches) - number,
                )
                break
            continue
        in_a_row = 0
        pairs = {pair for block in batch for pair in block.pairs}
        judged |= pairs
        matches += [(item, pairs) for item in answer]
    return matches, judged, failed


def link_semantic_cadence_lines(
    repo: CompanyLinesRepo,
    cik: str,
    *,
    llm: Any = None,
    unified_out: Optional[list[str]] = None,
    stats_out: Optional[dict[str, int]] = None,
    max_batch_chars: int = _MAX_BATCH_CHARS,
) -> int:
    """Use a skeptical LLM + deterministic math/accounting guards to unify genuinely
    identical annual-only and quarterly-only lines, caching reviewed non-matches on
    ``company_lines.not_same_line``.

    Returns the number of cross-cadence line pairs unified. *stats_out* gets
    ``semantic_failed_batches`` and ``semantic_ambiguous`` when there are any.
    """
    candidates = find_semantic_cadence_candidates(repo, cik)
    if not candidates:
        return 0
    verifier = llm if llm is not None else _default_llm()
    if verifier is None:
        return 0

    raw_matches, judged, failed = _ask_all(
        verifier, _batches(candidates, max_batch_chars), cik
    )
    if failed and stats_out is not None:
        stats_out["semantic_failed_batches"] = failed
    if not judged:
        return 0

    by_annual = {g["annual_line_id"]: g for g in candidates}
    proposed: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    seen: set[_Pair] = set()
    for item, asked in raw_matches:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("confidence") or "").lower() != "high":
            continue
        alid = str(item.get("annual_line_id") or "")
        qlid = str(item.get("quarterly_line_id") or "")
        if (alid, qlid) not in asked or (alid, qlid) in seen:
            continue
        seen.add((alid, qlid))
        grp = by_annual[alid]
        qc = next(
            c for c in grp["quarterly_candidates"] if c["quarterly_line_id"] == qlid
        )
        # Re-verify domain & figure-math guards deterministically
        if are_distinct_net_income(grp["annual"]["concept"], qc["concept"]):
            continue
        if not grp["dimension"] and is_distinct_official_tags(
            grp["annual"]["concept"], qc["concept"]
        ):
            continue
        if are_incompatible_concepts(
            grp["annual"]["concept"],
            qc["concept"],
            grp["annual"]["label"],
            qc["label"],
        ):
            continue
        if cross_cadence_figures_contradict(
            grp["statement_type"],
            grp["annual_by_year"],
            qc["filed_by_year"],
            aconcept=grp["annual"]["concept"],
            alabel=grp["annual"]["label"],
            qconcept=qc["concept"],
            qlabel=qc["label"],
        ):
            continue
        proposed.append((alid, qlid, grp, qc))

    # Enforce strict 1-to-1 bijection
    a_counts = Counter(a for a, _, _, _ in proposed)
    q_counts = Counter(q for _, q, _, _ in proposed)
    valid = [
        (a, q, grp, qc)
        for a, q, grp, qc in proposed
        if a_counts[a] == 1 and q_counts[q] == 1
    ]
    matched_annuals = {a for a, _, _, _ in valid}
    ambiguous = len(proposed) - len(valid)
    if ambiguous:
        # which of them is right is not known: nothing is linked, and the pairs count as
        # reviewed so that the same question is not asked at every load
        logger.warning(
            "semantic line links for %s: %d match(es) name a line twice, not linked: %s",
            cik,
            ambiguous,
            ", ".join(
                f"{a} = {q}"
                for a, q, _, _ in proposed
                if a_counts[a] > 1 or q_counts[q] > 1
            ),
        )
        if stats_out is not None:
            stats_out["semantic_ambiguous"] = ambiguous

    now = datetime.now(timezone.utc)
    lines_by_stmt: dict[str, dict[str, dict[str, Any]]] = {}

    def _stmt_map(stmt: str) -> dict[str, dict[str, Any]]:
        if stmt not in lines_by_stmt:
            lines_by_stmt[stmt] = {
                str(d["line_id"]): dict(d)
                for d in repo.lines(cik, stmt)
                if d.get("line_id")
            }
        return lines_by_stmt[stmt]

    linked = 0
    for alid, qlid, grp, qc in valid:
        lmap = _stmt_map(grp["statement_type"])
        if alid not in lmap or qlid not in lmap:
            continue
        aline = dict(lmap[alid])
        qline = dict(lmap[qlid])
        merged_concepts = list(
            dict.fromkeys(
                [*(aline.get("concepts") or []), *(qline.get("concepts") or [])]
            )
        )
        afirst = dict(aline.get("first_period") or {})
        qfirst = (qline.get("first_period") or {}).get("quarterly")
        if qfirst and not afirst.get("quarterly"):
            afirst["quarterly"] = qfirst
        ahidden = dict(aline.get("hidden") or {})
        if (qline.get("hidden") or {}).get("quarterly"):
            ahidden["quarterly"] = True
        qmetrics = qline.get("metrics")
        if isinstance(qmetrics, Mapping) and qmetrics:
            ametrics = dict(aline.get("metrics") or {})
            for mk, mv in qmetrics.items():
                ametrics.setdefault(mk, mv)
            aline["metrics"] = ametrics
        aline.update(
            concepts=merged_concepts, first_period=afirst, hidden=ahidden, q4_due=True
        )
        qline["merged_into"] = {"line_id": alid, "by": "load", "at": now}
        try:
            repo.move_row("quarterly", qc["quarterly_row_id"], {"line_id": alid})
            repo.save_lines([aline, qline])
            lmap[alid] = aline
            lmap[qlid] = qline
            linked += 1
            if unified_out is not None and alid not in unified_out:
                unified_out.append(alid)
        except Exception as exc:  # noqa: BLE001 - frozen company or transient write error
            logger.warning(
                "semantic line link %s -> %s skipped for %s: %s", qlid, alid, cik, exc
            )

    # Persist reviewed non-matches on surviving annual company_lines docs so repeat
    # runs never re-query the LLM unless a line's concepts change.
    rejected_to_save: list[dict[str, Any]] = []
    for grp in candidates:
        alid = grp["annual_line_id"]
        if alid in matched_annuals:
            continue
        lmap = _stmt_map(grp["statement_type"])
        if alid not in lmap:
            continue
        aline = dict(lmap[alid])
        existing_not = list(
            dict.fromkeys(str(x) for x in (aline.get("not_same_line") or []))
        )
        added = False
        for qc in grp["quarterly_candidates"]:
            if (alid, qc["quarterly_line_id"]) not in judged:
                continue
            pkey = qc["pair_key"]
            if pkey not in existing_not:
                existing_not.append(pkey)
                added = True
        if added:
            aline["not_same_line"] = existing_not
            lmap[alid] = aline
            rejected_to_save.append(aline)

    if rejected_to_save:
        try:
            repo.save_lines(rejected_to_save)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "semantic line links for %s: the reviewed pairs were not stored, so "
                "they are asked again: %s",
                cik,
                exc,
            )

    return linked
