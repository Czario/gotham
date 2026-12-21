"""The cases the rules leave open, and the check of an answer to them (D-245).

A person or a model may say which line a metric is. Either way the answer names lines of
the company, never a figure, and ``refuse`` holds it against the same figures the rules
use before anybody sees it.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from typing import NamedTuple, Optional

from gotham.domain.metrics.assign import (
    MetricLine,
    MetricPlan,
    PeriodKey,
    entry_in,
    lines_in,
    period_name,
)
from gotham.domain.metrics.catalog import METRICS, metric
from gotham.domain.metrics.checks import impossible, is_under

__all__ = ["Question", "latest_period", "questions", "refuse"]

#: with fewer lines in a period the statement itself is missing, not the metric
_LINES_OF_A_STATEMENT = 5


class Question(NamedTuple):
    metric: str
    #: the periods without a clear line, oldest first
    periods: tuple[str, ...]
    #: the lines the rules could not choose between; none when no line was found at all
    candidates: tuple[str, ...]
    #: the latest period is one of them: the figure people look at first
    latest: bool
    #: the same question has the same key, so it is asked once
    key: str


def latest_period(lines: Iterable[MetricLine]) -> Optional[PeriodKey]:
    """The last year with figures, or the last quarter of a company without a year."""
    periods = {p for line in lines for p in line.figures}
    years = [p for p in periods if p[0] == "annual"]
    return max(years or periods, default=None)


def _key(name: str, latest: PeriodKey, candidates: Sequence[str]) -> str:
    text = "|".join(
        [name, metric(name).meaning, period_name(latest), *sorted(candidates)]
    )
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def questions(lines: Sequence[MetricLine], plan: MetricPlan) -> list[Question]:
    latest = latest_period(lines)
    if latest is None:
        return []
    found: list[Question] = []
    for wanted in METRICS:
        name = wanted.key
        if name in plan.review:
            open_lines = plan.review[name]
            periods = sorted({p for names in open_lines.values() for p in names})
            candidates = tuple(sorted(open_lines))
            found.append(
                Question(
                    name,
                    tuple(periods),
                    candidates,
                    period_name(latest) in periods,
                    _key(name, latest, candidates),
                )
            )
        elif (
            wanted.expected
            and _has_statement(wanted.statements, latest, lines)
            and not _has_line(name, latest, lines, plan.metrics)
            and not (
                wanted.worked_out_from
                and all(
                    _has_line(k, latest, lines, plan.metrics)
                    for k in wanted.worked_out_from
                )
            )
        ):
            found.append(
                Question(name, (period_name(latest),), (), True, _key(name, latest, ()))
            )
    return found


def _has_statement(
    statements: Sequence[str], period: PeriodKey, lines: Iterable[MetricLine]
) -> bool:
    filed = sum(ln.statement in statements and period in ln.figures for ln in lines)
    return filed >= _LINES_OF_A_STATEMENT


def _has_line(
    name: str,
    period: PeriodKey,
    lines: Iterable[MetricLine],
    given: Mapping[str, Mapping[str, Mapping]],
) -> bool:
    for line in lines:
        record = given.get(line.line_id, {}).get(name)
        if record is None or period not in line.figures:
            continue
        if period_name(period) not in (record.get("not_in") or {}).get(period[0], []):
            return True
    return False


def refuse(
    question: Question,
    line_ids: Sequence[str],
    lines: Sequence[MetricLine],
    plan: MetricPlan,
) -> Optional[str]:
    """Why these lines cannot be the metric, or None when nothing speaks against it.

    Several lines mean that the metric is all of them together.
    """
    wanted = metric(question.metric)
    by_id = {line.line_id: line for line in lines}
    latest = latest_period(lines)
    if latest is None or not line_ids or len(set(line_ids)) != len(line_ids):
        return "no lines, or one line twice"
    entries = []
    for line_id in line_ids:
        line = by_id.get(line_id)
        if line is None or line.statement not in wanted.statements:
            return "a line that is not on the statement of this metric"
        entry = entry_in(line, latest)
        if entry is None:
            return f"a line without a figure in {period_name(latest)}"
        others = [
            key
            for key, record in plan.metrics.get(line_id, {}).items()
            if key != question.metric and record.get("status") == "proven"
        ]
        if others:
            return f"a line that is proven to be {others[0]}"
        entries.append(entry)
    if any(is_under(a, b) for a in entries for b in entries if a is not b):
        return "a line together with a part of it"
    if len({e.value > 0 for e in entries if e.value}) > 1:
        return "lines of opposite sign"
    together = entries[0]._replace(value=sum(e.value for e in entries))
    if impossible(question.metric, together, lines_in(lines, latest)):
        return "a line that counts more or less than the metric"
    return None
