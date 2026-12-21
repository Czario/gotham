"""Ask the LLM which line an open metric is (D-245).

It is asked once per company, only about cases the rules left open, and it answers with
lines, never with figures. The answer is checked against the filing's figures and kept as
a suggestion: an admin decides.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

from gotham.domain.metrics.assign import MetricLine, MetricPlan, period_name
from gotham.domain.metrics.catalog import metric
from gotham.domain.metrics.checks import is_parked
from gotham.domain.metrics.questions import Question, refuse
from gotham.harness.context.untrusted import UNTRUSTED_RULE, frame_untrusted
from gotham.harness.models.llm_json import parse_llm_json

logger = logging.getLogger(__name__)

__all__ = ["suggest_lines"]

#: enough years to see a line end or a total split
_YEARS_SHOWN = 3
_ANSWERS = ("line", "not_reported", "unsure")

_TASK = """\
You read the financial statements of ONE company. For each metric below, say which line
of the statement it is.

- Judge by meaning: the label, the place in the outline (path) and the figures. A
  familiar tag may be used for only a part of the metric.
- A line with "on_statement": false was filed but does not stand on the printed
  statement, and its label is often only the name of the tag. Prefer a line that stands
  there when both fit.
- Choose the total, not a part of it. A line for one subsidiary, product or kind of
  asset is a part when the statement shows the others too.
- When the company files the metric in separate parts and no total (cost of goods and
  cost of services, say), name all the parts; they will be added up. That there is no
  total is no reason for "unsure". That one line may include another is.
- Answer "not_reported" when the company has no such line, and "unsure" when the lines
  do not settle it. A wrong line is worse than no line.
- Never state or compute a figure. Use only the line ids given.

Return ONLY JSON:
{"answers": [{"metric": "<key>", "answer": "line" | "not_reported" | "unsure",
"line_ids": ["L1"], "reason": "<one short sentence>"}]}
"""


def _table(lines: Sequence[MetricLine]) -> list[dict[str, Any]]:
    """The lines as the model sees them, with short ids it can copy without a mistake."""
    periods = sorted({p for ln in lines for p in ln.figures if p[0] == "annual"})
    periods = periods or sorted({p for ln in lines for p in ln.figures})
    shown = periods[-_YEARS_SHOWN:]
    table = []
    for number, line in enumerate(lines, 1):
        figures = {
            period_name(p): line.figures[p].value for p in shown if p in line.figures
        }
        if not figures:
            continue
        tag, label, path = line.rows.get(shown[-1][0]) or next(iter(line.rows.values()))
        place = {"on_statement": False} if is_parked(path) else {"path": path}
        table.append(
            {
                "id": f"L{number}",
                "statement": line.statement,
                **place,
                "label": label,
                "tag": tag,
                "figures": figures,
            }
        )
    return sorted(table, key=lambda row: (row["statement"], row.get("path", "~")))


def _prompt(open_cases: Sequence[Question], lines: Sequence[MetricLine]) -> str:
    wanted = [
        {
            "metric": q.metric,
            "name": metric(q.metric).label,
            "meaning": metric(q.metric).meaning,
            "statement": metric(q.metric).statements[0],
            "lines_the_rules_could_not_choose_between": [
                f"L{number}"
                for number, line in enumerate(lines, 1)
                if line.line_id in q.candidates
            ],
        }
        for q in open_cases
    ]
    statements = {s for q in open_cases for s in metric(q.metric).statements}
    rows = [row for row in _table(lines) if row["statement"] in statements]
    table = "\n".join(json.dumps(row) for row in rows)
    return "\n\n".join(
        (
            _TASK,
            UNTRUSTED_RULE,
            f"Metrics:\n{json.dumps(wanted, indent=1)}",
            f"Lines:\n{frame_untrusted(table, source='company filings')}",
        )
    )


def suggest_lines(
    llm: Any,
    open_cases: Sequence[Question],
    lines: Sequence[MetricLine],
    plan: MetricPlan,
) -> dict[str, dict[str, Any]]:
    """``{metric: suggestion}`` for the cases the model answered.

    A case without a usable answer is left out, so the next load asks again.
    """
    try:
        raw = llm.invoke(_prompt(open_cases, lines))
        text = raw if isinstance(raw, str) else str(getattr(raw, "content", raw))
        parsed = parse_llm_json(text, fences="regex", object_slice="outer")
        answers = parsed.get("answers") if isinstance(parsed, dict) else None
    except Exception as exc:  # noqa: BLE001 - no answer means no suggestion
        logger.warning("metric suggestion failed: %s", exc)
        return {}
    cases = {q.metric: q for q in open_cases}
    ids = {f"L{number}": line.line_id for number, line in enumerate(lines, 1)}
    found: dict[str, dict[str, Any]] = {}
    for answer in answers if isinstance(answers, list) else []:
        if not isinstance(answer, dict) or answer.get("answer") not in _ANSWERS:
            continue
        case = cases.get(str(answer.get("metric")))
        if case is None:
            continue
        suggestion: dict[str, Any] = {
            "by": "llm",
            "answer": answer["answer"],
            "line_ids": [],
            "reason": str(answer.get("reason") or "")[:300],
        }
        if answer["answer"] == "line":
            named = answer.get("line_ids")
            named = named if isinstance(named, list) else []
            chosen = [ids.get(str(i), "") for i in named]
            refused = refuse(case, chosen, lines, plan)
            if refused:
                suggestion["answer"] = "refused"
                suggestion["refused"] = refused
            else:
                suggestion["line_ids"] = chosen
        found[case.metric] = suggestion
    return found
