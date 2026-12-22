"""LLM-assisted semantic linking of annual-only and quarterly-only ``company_lines``.

Most lines share an exact or FASB-equivalent XBRL tag across 10-K and 10-Q and are
linked deterministically by ``plan_lines`` / ``reconcile_cadence_lines``. Many other
lines genuinely exist in only ONE cadence (annual-only 10-K footnote disclosures, or
quarterly-only interim items) and MUST keep their own single-cadence ``line_id``.

This module handles the semantic middle ground: when 10-K and 10-Q report the exact
same economic line item (or breakdown member under the same parent metric) under
different XBRL tags or slightly different labels/axes, a single batched, skeptical
LLM call proposes high-confidence 1-to-1 links, and deterministic code guards validate
every proposed pair before merging ``quarterly_line_id`` into ``annual_line_id``.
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
from gotham.harness.models.llm_json import parse_llm_json

logger = logging.getLogger(__name__)

__all__ = ["find_semantic_cadence_candidates", "link_semantic_cadence_lines"]

_STATEMENT_TYPES = ("income", "balancesheet", "cashflow")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_STOPWORDS = frozenset(
    {
        "us",
        "gaap",
        "ifrs",
        "full",
        "custom",
        "member",
        "axis",
        "and",
        "or",
        "of",
        "the",
        "in",
        "to",
        "for",
        "on",
        "from",
        "by",
        "a",
        "net",
        "other",
        "total",
    }
)


def _tokens(concept: str, label: str) -> set[str]:
    local = str(concept or "").rpartition(":")[2]
    raw = f"{local} {label or ''}"
    return {w.lower() for w in _WORD.findall(raw) if len(w) > 2} - _STOPWORDS


def _sample_figures(
    values: list[dict], concept_id: Any, cadence: str
) -> dict[str, float]:
    out: dict[str, float] = {}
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
        if fy is None or not isinstance(val, (int, float)) or isinstance(val, bool):
            continue
        key = f"FY{fy}-Q{q}" if (cadence == "quarterly" and q) else f"FY{fy}"
        out[key] = float(val)
    # Keep at most the 4 most recent periods to keep prompts compact
    return dict(sorted(out.items())[-4:])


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
    """Find plausible ``(annual_only, quarterly_only)`` candidate groups per statement slot.

    Returns a list of candidate groups ready for LLM review; empty when no ambiguous
    cross-cadence pairs exist.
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

        for alid in a_only:
            arow = a_by_lid[alid][0]
            aslot = _owner_slot(line_map, smap, alid)
            aconcept = str(arow.get("concept") or "")
            alabel = str(arow.get("label") or "")
            atokens = _tokens(aconcept, alabel)

            q_cands: list[dict[str, Any]] = []
            for qlid in q_only:
                if _owner_slot(line_map, smap, qlid) != aslot:
                    continue
                qrow = q_by_lid[qlid][0]
                qconcept = str(qrow.get("concept") or "")
                qlabel = str(qrow.get("label") or "")
                if are_distinct_net_income(aconcept, qconcept):
                    continue
                if not aslot[0] and is_distinct_official_tags(aconcept, qconcept):
                    continue
                if are_incompatible_concepts(aconcept, qconcept, alabel, qlabel):
                    continue
                qtokens = _tokens(qconcept, qlabel)
                same_owner_breakdown = aslot[0] and aslot[1] is not None
                if not (atokens & qtokens) and not same_owner_breakdown:
                    continue
                q_cands.append(
                    {
                        "quarterly_line_id": qlid,
                        "quarterly_row_id": qrow["_id"],
                        "concept": qconcept,
                        "label": qlabel,
                        "path": str(qrow.get("path") or ""),
                        "slice": line_map[qlid].get("slice"),
                        "figures": _sample_figures(q_values, qrow["_id"], "quarterly"),
                    }
                )
            if q_cands:
                groups.append(
                    {
                        "statement_type": stmt,
                        "dimension": aslot[0],
                        "breakdown_of": aslot[1],
                        "annual_line_id": alid,
                        "annual": {
                            "concept": aconcept,
                            "label": alabel,
                            "path": str(arow.get("path") or ""),
                            "slice": line_map[alid].get("slice"),
                            "figures": _sample_figures(a_values, arow["_id"], "annual"),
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


def link_semantic_cadence_lines(
    repo: CompanyLinesRepo,
    cik: str,
    *,
    llm: Any = None,
) -> int:
    """Use a skeptical LLM call to unify genuinely identical annual-only and
    quarterly-only lines that differ in tag, label, or grouping header.

    Returns the number of cross-cadence line pairs unified.
    """
    candidates = find_semantic_cadence_candidates(repo, cik)
    if not candidates:
        return 0
    verifier = llm if llm is not None else _default_llm()
    if verifier is None:
        return 0

    prompt_items = [
        {
            "statement_type": g["statement_type"],
            "is_breakdown": g["dimension"],
            "breakdown_of_line_id": g["breakdown_of"],
            "annual_line_id": g["annual_line_id"],
            "annual_row": g["annual"],
            "quarterly_candidates": [
                {k: v for k, v in qc.items() if k != "quarterly_row_id"}
                for qc in g["quarterly_candidates"]
            ],
        }
        for g in candidates
    ]
    prompt = (
        "You are a strict CPA reviewing unlinked Annual (10-K) vs Quarterly (10-Q) rows "
        "of ONE company's financial statements.\n\n"
        f"{json.dumps(prompt_items, indent=2)}\n\n"
        "Rules:\n"
        "- Many rows genuinely exist ONLY in 10-K (annual-only footnotes/breakdowns) or "
        "ONLY in 10-Q (interim-only items). DEFAULT is NOT to match them.\n"
        "- Only match an annual_line_id to a quarterly_line_id with confidence='high' "
        "when BOTH represent the EXACT SAME economic line item (or exact same breakdown "
        "member/slice under the same parent metric, e.g. 'Foreign' vs 'Non-US', or the "
        "same tag/slice under differently named synthetic headers).\n"
        "- Never match two different financial instruments, different assets/liabilities, "
        "or a sub-component to a total.\n"
        'Return ONLY JSON: {"matches": [{"annual_line_id": "...", '
        '"quarterly_line_id": "...", "confidence": "high" | "medium" | "low", '
        '"reason": "<short sentence>"}]}'
    )

    try:
        raw = verifier.invoke(prompt)
        text = raw if isinstance(raw, str) else str(getattr(raw, "content", raw))
        parsed = parse_llm_json(text, fences="regex", object_slice="none")
    except Exception as exc:  # noqa: BLE001 - fail closed on LLM error
        logger.debug("semantic line linker LLM unavailable for %s: %s", cik, exc)
        return 0

    if not isinstance(parsed, Mapping):
        return 0
    raw_matches = parsed.get("matches")
    if not isinstance(raw_matches, list) or not raw_matches:
        return 0

    by_annual = {g["annual_line_id"]: g for g in candidates}
    proposed: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    for item in raw_matches:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("confidence") or "").lower() != "high":
            continue
        alid = str(item.get("annual_line_id") or "")
        qlid = str(item.get("quarterly_line_id") or "")
        grp = by_annual.get(alid)
        if grp is None:
            continue
        qc = next(
            (c for c in grp["quarterly_candidates"] if c["quarterly_line_id"] == qlid),
            None,
        )
        if qc is None:
            continue
        # Re-verify domain guards deterministically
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
        proposed.append((alid, qlid, grp, qc))

    if not proposed:
        return 0

    # Enforce strict 1-to-1 bijection
    a_counts = Counter(a for a, _, _, _ in proposed)
    q_counts = Counter(q for _, q, _, _ in proposed)
    valid = [
        (a, q, grp, qc)
        for a, q, grp, qc in proposed
        if a_counts[a] == 1 and q_counts[q] == 1
    ]
    if not valid:
        return 0

    now = datetime.now(timezone.utc)
    lines_by_stmt: dict[str, dict[str, dict[str, Any]]] = {}
    linked = 0
    for alid, qlid, grp, qc in valid:
        stmt = grp["statement_type"]
        if stmt not in lines_by_stmt:
            lines_by_stmt[stmt] = {
                str(d["line_id"]): dict(d)
                for d in repo.lines(cik, stmt)
                if d.get("line_id")
            }
        lmap = lines_by_stmt[stmt]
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
        aline.update(concepts=merged_concepts, first_period=afirst, hidden=ahidden)
        qline["merged_into"] = {"line_id": alid, "by": "load", "at": now}
        try:
            repo.move_row("quarterly", qc["quarterly_row_id"], {"line_id": alid})
            repo.save_lines([aline, qline])
            lmap[alid] = aline
            lmap[qlid] = qline
            linked += 1
        except Exception as exc:  # noqa: BLE001 - frozen company or transient write error
            logger.warning(
                "semantic line link %s -> %s skipped for %s: %s", qlid, alid, cik, exc
            )
    return linked
