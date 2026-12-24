"""Give the lines of a company their metric keys (D-244).

Runs after every load, when the rows have their line ids. The rules are in
``domain/metrics``; this module only brings the stored rows and figures to them. What
the rules leave open is kept in ``metric_reviews`` for a person, with a suggestion of the
LLM when ``METRIC_LLM_SUGGEST`` is on (D-245).
"""

from __future__ import annotations

import logging
from typing import Any

from gotham.application.normalization.filing_lines import STATEMENT_TYPES
from gotham.application.normalization.metric_suggestions import suggest_lines
from gotham.application.normalization.runtime import MetricLinesRepo, runtime
from gotham.domain.concepts.company_line import CADENCES
from gotham.domain.concepts.line_survivors import build_survivor_map, survivor
from gotham.domain.metrics.assign import Figure, MetricLine, MetricPlan, plan_metrics
from gotham.domain.metrics.catalog import METRICS, metric
from gotham.domain.metrics.questions import questions

logger = logging.getLogger(__name__)

__all__ = ["give_metric_keys", "plan_company_metrics"]


#: of the rows TrueGrids adds, only these are money; the others are margins and ratios
_OUR_TOTALS = frozenset(m.ours for m in METRICS if m.ours)


def _is_line(row: dict) -> bool:
    """A line the company filed: no breakdown, no header, nothing we made up."""
    return (
        bool(row.get("line_id"))
        and not row.get("dimension_concept")
        and not row.get("abstract")
        and not row.get("hide")
        and (
            not str(row.get("concept")).startswith("system:")
            or row.get("concept") in _OUR_TOTALS
        )
    )


def _figures(values: list[dict], cadence: str) -> dict[Any, dict]:
    found: dict[Any, dict] = {}
    for doc in values:
        period = doc.get("reporting_period") or {}
        year = period.get("fiscal_year")
        quarter = period.get("quarter") if cadence == "quarterly" else 0
        try:
            value = float(str(doc.get("value")))
        except ValueError:
            continue
        if year is None or quarter is None:
            continue
        found.setdefault(doc.get("concept_id"), {})[
            (cadence, int(year), int(quarter))
        ] = Figure(
            value,
            bool(doc.get("calculated")),
            str(doc.get("reported_concept") or ""),
        )
    return found


def _lines(repo: MetricLinesRepo, cik: str) -> list[MetricLine]:
    all_line_docs = [
        line
        for statement in STATEMENT_TYPES
        for line in repo.lines(cik, statement)
        if line.get("line_id")
    ]
    smap = build_survivor_map(all_line_docs)

    rows: dict[str, dict[str, tuple[str, str, str]]] = {}
    figures: dict[str, dict] = {}
    statements: dict[str, str] = {}
    for cadence in CADENCES:
        values = _figures(repo.figures(cik, cadence), cadence)
        for statement in STATEMENT_TYPES:
            for row in filter(_is_line, repo.rows(cik, statement, cadence)):
                line_id = survivor(smap, str(row["line_id"]))
                statements[line_id] = statement
                rows.setdefault(line_id, {})[cadence] = (
                    str(row.get("concept") or ""),
                    str(row.get("label") or ""),
                    str(row.get("path") or ""),
                )
                figures.setdefault(line_id, {}).update(values.get(row["_id"], {}))

    known_metrics: dict[str, dict[str, dict[str, Any]]] = {}
    known_not: dict[str, dict[str, list[str]]] = {}
    extra_concepts: dict[str, list[str]] = {}
    # Load survivors first so a survivor's own metrics/not_metrics always win on conflict
    ordered_docs = sorted(
        all_line_docs, key=lambda d: 1 if str(d["line_id"]) in smap else 0
    )
    for line in ordered_docs:
        raw_id = str(line["line_id"])
        target_id = survivor(smap, raw_id)
        m_bucket = known_metrics.setdefault(target_id, {})
        for k, v in (line.get("metrics") or {}).items():
            m_bucket.setdefault(k, v)
        n_bucket = known_not.setdefault(target_id, {})
        for k, periods in (line.get("not_metrics") or {}).items():
            existing = n_bucket.setdefault(k, [])
            for p in periods or ():
                if p not in existing:
                    existing.append(p)
        c_bucket = extra_concepts.setdefault(target_id, [])
        for tag in line.get("concepts") or ():
            if tag and tag not in c_bucket:
                c_bucket.append(str(tag))

    return [
        MetricLine(
            i,
            statements[i],
            rows[i],
            figures[i],
            known_metrics.get(i, {}),
            known_not.get(i, {}),
            tuple(extra_concepts.get(i, ())),
        )
        for i in statements
    ]


def plan_company_metrics(repo: MetricLinesRepo, cik: str) -> MetricPlan:
    """What ``give_metric_keys`` would write; reads only and never asks the LLM."""
    return plan_metrics(_lines(repo, cik))


def give_metric_keys(
    repo: MetricLinesRepo, cik: str, *, allow_llm: bool = True
) -> MetricPlan:
    lines = _lines(repo, cik)
    plan = plan_metrics(lines)
    repo.save_metrics(cik, plan.metrics)
    repo.save_reviews(cik, _reviews(repo, cik, lines, plan, allow_llm=allow_llm))
    return plan


def _reviews(
    repo: MetricLinesRepo,
    cik: str,
    lines: list[MetricLine],
    plan: MetricPlan,
    *,
    allow_llm: bool = True,
) -> list[dict]:
    """The open cases, each with the suggestion it got before or gets now.

    A suggestion never gives a key: compare reads ``metrics`` on the line, and only the
    rules or an admin write that.
    """
    before = repo.reviews(cik)
    asked = {d.get("question"): d["suggestion"] for d in before if d.get("suggestion")}
    answers_given = {d["metric_key"]: d["answer"] for d in before if d.get("answer")}
    # "not reported" stays true until the rules find a line that could be the metric
    not_reported = {k for k, a in answers_given.items() if not a["line_ids"]}
    found = [
        q
        for q in questions(lines, plan)
        if q.candidates or q.metric not in not_reported
    ]
    pending = [q for q in found if q.latest and q.key not in asked]
    llm = _suggestion_llm() if (allow_llm and pending) else None
    if llm is not None:
        answers = suggest_lines(llm, pending, lines, plan)
        asked.update({q.key: answers[q.metric] for q in pending if q.metric in answers})
    return [
        {
            "cik": cik,
            "metric_key": q.metric,
            "label": metric(q.metric).label,
            "meaning": metric(q.metric).meaning,
            "statement_types": list(metric(q.metric).statements),
            "periods": list(q.periods),
            "latest": q.latest,
            "candidates": list(q.candidates),
            "question": q.key,
            "suggestion": asked.get(q.key),
            **(
                {"answer": answers_given[q.metric]} if q.metric in answers_given else {}
            ),
        }
        for q in found
    ]


def _suggestion_llm() -> Any:
    try:
        rt = runtime()
        if rt.metric_llm_suggest_enabled():
            return rt.build_llm(format_json=True)
    except Exception as exc:  # noqa: BLE001 - no LLM means no suggestion
        logger.warning("metric suggestion LLM unavailable: %s", exc)
    return None
