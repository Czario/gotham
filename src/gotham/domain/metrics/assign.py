"""Which line of a company is which metric (D-244).

The answer is given per period and kept on the line, under ``metrics``::

    {"revenue": {"by": "rule", "status": "proven", "checked": 12, "not_in": {...}}}

- ``status`` is ``proven`` when the company's own figures show it in at least one
  period (``checked`` counts them), ``tag`` when only a known tag says so, ``name`` when
  in some period only the filing's own name for the line does, and ``sum``
  when in some period it is one of several lines that make the metric together;
- ``not_in`` lists, per cadence, the periods in which the line has a figure that is
  *not* the metric: a company may file its total under a tag for years and later use
  the tag for a part of it.

In one period a metric is the sum of the lines that have its key: one line, except for a
metric that is filed in parts (``SUM`` in the catalog). When the filing does not show
which line it is, no line is, and the case is returned for a person to decide. What an admin set
(``"by": "admin"``) wins in every period it covers; the rules fill the others.

Pure: no I/O.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, NamedTuple, Optional

from gotham.domain.concepts.line_match import tag_key
from gotham.domain.metrics.catalog import METRICS, SUM, TOTAL, Metric
from gotham.domain.metrics.checks import (
    Entry,
    Period,
    by_kind,
    impossible,
    is_parked,
    is_under,
    proofs,
    same,
)

__all__ = [
    "Figure",
    "MetricLine",
    "MetricPlan",
    "PeriodKey",
    "entry_in",
    "lines_in",
    "period_name",
    "plan_metrics",
]

#: once is a coincidence, or a gap in the stored figures
_YEARS_TO_TRUST = 2

PeriodKey = tuple[str, int, int]  # cadence, fiscal year, quarter (0 for a year)


class Figure(NamedTuple):
    value: float
    #: we computed it; it can be a metric but proves nothing
    calculated: bool = False
    #: the tag this figure was reported under; a row has only its latest one (D-261)
    tag: str = ""


class MetricLine(NamedTuple):
    """A line of the statement itself, never a breakdown or a grouping header."""

    line_id: str
    statement: str
    #: cadence -> the row's tag, label and path
    rows: Mapping[str, tuple[str, str, str]]
    figures: Mapping[PeriodKey, Figure]
    #: what the line already says under ``metrics``
    metrics: Mapping[str, Mapping[str, Any]] = {}
    #: metric -> the periods for which an admin said that this line is not the metric
    not_metrics: Mapping[str, Sequence[str]] = {}
    #: historical XBRL tags recorded on ``company_lines.concepts`` (including absorbed lines)
    extra_concepts: tuple[str, ...] = ()


class MetricPlan(NamedTuple):
    #: line_id -> its whole ``metrics`` field; lines without a metric are left out
    metrics: dict[str, dict[str, dict[str, Any]]]
    #: metric -> line_id -> the periods in which it is not clear which line it is
    review: dict[str, dict[str, list[str]]]


def period_name(period: PeriodKey) -> str:
    _, year, quarter = period
    return f"{year}-Q{quarter}" if quarter else str(year)


def entry_in(line: MetricLine, period: PeriodKey) -> Optional[Entry]:
    """The line as it stands in one period."""
    figure = line.figures.get(period)
    row = line.rows.get(period[0])
    if figure is None or row is None:
        return None
    concept, label, path = row
    tag = figure.tag or concept
    return Entry(line.line_id, line.statement, tag, label, path, figure.value)


def _tags_of(line: MetricLine) -> tuple[str, ...]:
    """Every tag the line is known by: recorded on it, or of one of its figures."""
    reported = sorted({f.tag for f in line.figures.values() if f.tag})
    return tuple(dict.fromkeys((*line.extra_concepts, *reported)))


_OURS = "system:"


class _Finder:
    """The lines of one period that may be a metric, best tag first."""

    def __init__(
        self,
        entries: Sequence[Entry],
        extra_tags: Optional[Mapping[str, Sequence[str]]] = None,
    ):
        self.entries = entries
        self.by_tag: dict[tuple[str, str], list[Entry]] = defaultdict(list)
        self.ours: dict[str, Entry] = {}
        for entry in entries:
            if entry.concept.startswith(_OURS):
                self.ours[entry.concept] = entry
            else:
                seen_keys: set[str] = set()
                for raw_tag in (
                    entry.concept,
                    *((extra_tags or {}).get(entry.line_id, ())),
                ):
                    if not raw_tag or raw_tag.startswith(_OURS):
                        continue
                    tk = tag_key(raw_tag)
                    if tk not in seen_keys:
                        seen_keys.add(tk)
                        self.by_tag[(entry.statement, tk)].append(entry)

    def tagged(self, metric: Metric) -> list[Entry]:
        tags = list(metric.tags)
        if metric.only_without:
            other = _METRIC[metric.only_without[0]]
            if other.ours not in self.ours and not self.tagged(other):
                tags += metric.only_without[1]
        for statement in metric.statements:
            seen_ids: set[str] = set()
            found: list[Entry] = []
            for tag in dict.fromkeys(tag_key(t) for t in tags):
                for entry in self.by_tag.get((statement, tag), []):
                    if entry.line_id not in seen_ids:
                        seen_ids.add(entry.line_id)
                        found.append(entry)
            if found:
                return found
        return []

    def tagged_as(self, key: str) -> list[Entry]:
        return self.tagged(_METRIC[key])

    def named(self, metric: Metric) -> list[Entry]:
        if not metric.name:
            return []
        name = re.compile(metric.name, re.I)
        return [
            e
            for e in self.entries
            if e.statement == metric.statements[0]
            and not e.concept.startswith(_OURS)
            and name.search(e.label.strip())
        ]

    def said(self, metric: Metric) -> list[Entry]:
        """The lines the filing itself calls by the metric's name."""
        if not metric.said:
            return []
        name = re.compile(metric.said, re.I)
        return [
            e
            for e in self.entries
            if e.statement == metric.statements[0]
            and not e.concept.startswith(_OURS)
            and not is_parked(e.path)
            and name.search(e.label.strip())
        ]

    def candidates(self, key: str) -> list[Entry]:
        metric = _METRIC[key]
        both = [*self.tagged(metric), *self.named(metric)]
        return list({e.line_id: e for e in both}.values())


_METRIC = {m.key: m for m in METRICS}


class _Case(NamedTuple):
    """One metric in one period."""

    tagged: list[Entry]
    #: the line with the most checks first
    proven: list[Entry]
    #: our own total of the parts the company filed
    ours: Optional[Entry] = None
    #: the lines the filing calls by the metric's name
    said: Sequence[Entry] = ()


def _one_figure(entries: Iterable[Entry]) -> bool:
    values = [abs(e.value) for e in entries]
    return bool(values) and all(same(v, values[0]) for v in values)


def _is_part(entry: Entry, others: Iterable[Entry]) -> bool:
    """It stands under one of the others; a part is never more than the whole."""
    return any(is_under(entry, o) and abs(entry.value) <= abs(o.value) for o in others)


def _outermost(entries: list[Entry]) -> list[Entry]:
    return [e for e in entries if not _is_part(e, entries)]


def _clear_winner(metric: Metric, case: _Case) -> Optional[Entry]:
    """The line the period itself points at."""
    if not case.tagged:
        return None
    if metric.choice != TOTAL or _one_figure(case.tagged):
        best = tag_key(case.tagged[0].concept)
        first = [e for e in case.tagged if tag_key(e.concept) == best]
        first = first if metric.choice != TOTAL else case.tagged
        shown = [e for e in first if e in case.proven] or _outermost(first)
        return shown[0] if _one_figure(shown) else None
    shown = [e for e in case.proven if e in case.tagged] or _outermost(case.tagged)
    if _one_figure(shown):
        return shown[0]
    if case.proven:
        # several totals hold (net sales, and net sales with fees): the widest is the metric
        return max(shown, key=lambda e: abs(e.value))
    return None


def _choose(
    metric: Metric, cases: Mapping[PeriodKey, _Case]
) -> tuple[dict[PeriodKey, Entry], dict[PeriodKey, list[Entry]]]:
    """The line of each period, and the periods that stay open."""
    chosen: dict[PeriodKey, Entry] = {}
    sure: Counter[str] = Counter()
    for period, case in cases.items():
        winner = _clear_winner(metric, case)
        if winner:
            chosen[period] = winner
            sure[winner.line_id] += winner in case.proven

    years: dict[str, set[int]] = defaultdict(set)
    for period, case in cases.items():
        for entry in case.proven:
            if entry not in case.tagged:
                years[entry.line_id].add(period[1])
    unknown = {i for i, y in years.items() if len(y) >= _YEARS_TO_TRUST}
    for period, case in cases.items():
        if period in chosen and chosen[period] in case.proven:
            continue
        for entry in case.proven:
            if entry.line_id in unknown or entry in case.said:
                chosen[period] = entry
                sure[entry.line_id] += 1
                break

    # a period that shows nothing itself follows the line the other periods show
    opened: dict[PeriodKey, list[Entry]] = {}
    beaten: dict[str, set[str]] = defaultdict(set)
    alike = {tag_key(t) for t in metric.alike}
    for period, case in cases.items():
        options = {e.line_id: e for e in (*case.tagged, *case.proven)}
        winner = chosen.get(period)
        if winner is None or winner not in case.proven:
            known = [e for e in options.values() if sure[e.line_id]]
            if known:
                known.sort(key=lambda e: -sure[e.line_id])
                # ranked metrics: the better tag stays, whatever else is proven
                if metric.choice == TOTAL or winner is None:
                    winner = chosen[period] = known[0]
        if winner is None:
            if options:
                opened[period] = list(options.values())
            continue
        for entry in case.tagged:
            if {tag_key(entry.concept), tag_key(winner.concept)} <= alike:
                continue
            if not same(abs(entry.value), abs(winner.value)):
                beaten[entry.line_id].add(winner.line_id)
    # a line that is a part or another fact elsewhere is the metric only where that is
    # shown, or once the line that was the metric is gone for good
    for period, winner in list(chosen.items()):
        better = beaten.get(winner.line_id)
        if not better or winner in cases[period].proven:
            continue
        if not _took_over(winner.line_id, better, period, cases):
            del chosen[period]
            opened[period] = [winner]
    for period, case in cases.items():
        nothing_else = period not in chosen and period not in opened
        if nothing_else and case.said and _one_figure(case.said):
            chosen[period] = case.said[0]
    # we total the parts only when the company files no total, so a tag is a part here
    for period, case in cases.items():
        if case.ours and not case.proven:
            chosen[period] = case.ours
            opened.pop(period, None)
    return chosen, opened


def _both_kinds(
    opened: Mapping[PeriodKey, list[Entry]], whole: Mapping[PeriodKey, Period]
) -> dict[PeriodKey, list[Entry]]:
    """The open periods in which products and services together are the metric.

    The statement's own total has to show it for the same two lines in two years.
    """
    found: dict[PeriodKey, list[Entry]] = {}
    years: dict[frozenset[str], set[int]] = defaultdict(set)
    for period, entries in opened.items():
        pair, shown = by_kind(entries, whole[period])
        revenue = max((e.value for e in whole[period].candidates("revenue")), default=0)
        # a year's figure left in a quarter is no cost of that quarter
        if not pair or sum(e.value for e in pair) > revenue:
            continue
        found[period] = pair
        if shown:
            years[frozenset(e.line_id for e in pair)].add(period[1])
    return {
        period: pair
        for period, pair in found.items()
        if len(years[frozenset(e.line_id for e in pair)]) >= _YEARS_TO_TRUST
    }


def _add_parts(
    metric: Metric, cases: Mapping[PeriodKey, _Case]
) -> tuple[dict[PeriodKey, list[Entry]], dict[PeriodKey, list[Entry]]]:
    """``_choose`` for a metric that is filed in parts: the lines of each period."""
    chosen: dict[PeriodKey, list[Entry]] = {}
    opened: dict[PeriodKey, list[Entry]] = {}
    for period, case in cases.items():
        lines = _parts_filed(metric, case.tagged)
        if lines is None:
            opened[period] = case.tagged
        elif lines:
            chosen[period] = lines
    return chosen, opened


def _parts_filed(metric: Metric, tagged: list[Entry]) -> Optional[list[Entry]]:
    """The lines to add up, or None when it is not clear whether one includes another."""
    by_tag: dict[str, list[Entry]] = defaultdict(list)
    for entry in tagged:
        by_tag[tag_key(entry.concept)].append(entry)
    found: list[Entry] = []
    covered: set[str] = set()
    for part in metric.parts:
        tag = next((t for t in map(tag_key, part.tags) if t in by_tag), None)
        if tag is None or tag in covered:
            continue
        if not _one_figure(by_tag[tag]):
            return None
        line = by_tag[tag][0]
        inside = {tag_key(t) for t in part.covers} & set(by_tag)
        pieces = [e for t in inside for e in by_tag[t] if e.value]
        if pieces and not (
            same(abs(line.value), sum(abs(e.value) for e in pieces))
            or all(is_under(e, line) for e in pieces)
        ):
            return None
        covered |= inside
        found.append(line)
    values = [e.value for e in found if e.value]
    if len({v > 0 for v in values}) > 1 or len(set(values)) < len(values):
        # one figure under two tags is one debt, not two
        return None
    return found


def _took_over(
    line_id: str,
    better: set[str],
    period: PeriodKey,
    cases: Mapping[PeriodKey, _Case],
) -> bool:
    """The lines that beat this one ended before ``period``, at least two years ago."""

    def years(ids: set[str]) -> set[int]:
        return {
            p[1]
            for p, case in cases.items()
            if any(e.line_id in ids for e in case.tagged)
        }

    last = max(years(better), default=0)
    since = {y for y in years({line_id}) if y > last}
    return period[1] > last and len(since) >= _YEARS_TO_TRUST


def lines_in(lines: Iterable[MetricLine], period: PeriodKey) -> Period:
    """One period as the checks see it."""
    here = [e for ln in lines if (e := entry_in(ln, period))]
    return Period(here, _Finder(here).tagged_as)


def _said_by_admin(line: MetricLine, key: str) -> set[PeriodKey]:
    """The periods in which an admin said that this line is the metric.

    The answer holds for later periods of the line too, until its record says otherwise.
    """
    record = line.metrics.get(key) or {}
    if record.get("by") != "admin":
        return set()
    not_in = record.get("not_in") or {}
    return {p for p in line.figures if period_name(p) not in not_in.get(p[0], ())}


def _turned_down(line: MetricLine, key: str, period: PeriodKey, proven: bool) -> bool:
    """An admin said that this line is not the metric.

    A later period follows the last answer, unless its own figures prove the line.
    """
    names = [n for n in line.not_metrics.get(key, ()) if ("-Q" in n) == bool(period[2])]
    name = period_name(period)
    return name in names or (not proven and bool(names) and name > max(names))


def plan_metrics(lines: Iterable[MetricLine]) -> MetricPlan:
    """Give the metrics of one company their lines."""
    lines = [ln for ln in lines if ln.figures]
    line_of = {ln.line_id: ln for ln in lines}
    periods = sorted({p for line in lines for p in line.figures})
    cases: dict[str, dict[PeriodKey, _Case]] = defaultdict(dict)
    whole: dict[PeriodKey, Period] = {}
    extra_tags = {ln.line_id: tags for ln in lines if (tags := _tags_of(ln))}
    for period in periods:
        here = [e for line in lines if (e := entry_in(line, period))]
        filed = {ln.line_id for ln in lines if not _computed(ln, period)}
        finder = _Finder(here, extra_tags)
        all_lines = whole[period] = Period(here, finder.tagged_as)
        reported = _Finder([e for e in here if e.line_id in filed], extra_tags)
        shown = proofs(Period(reported.entries, reported.candidates))
        by_id = {e.line_id: e for e in here}
        for metric in METRICS:
            tagged = [
                e
                for e in finder.tagged(metric)
                if not impossible(metric.key, e, all_lines)
                and not _turned_down(line_of[e.line_id], metric.key, period, False)
            ]
            checks = shown.get(metric.key, {})
            proven = [
                e
                for i in sorted(checks, key=lambda i: -checks[i])
                if not impossible(metric.key, e := by_id[i], all_lines)
                and not _turned_down(line_of[i], metric.key, period, True)
            ]
            if metric.choice == TOTAL:
                # a line that stands under another candidate is a part of it, also when
                # its figure happens to fit the arithmetic
                tagged = _outermost(tagged)
                proven = [e for e in proven if not _is_part(e, tagged)]
            ours = finder.ours.get(metric.ours)
            said = [
                e
                for e in finder.said(metric)
                if not impossible(metric.key, e, all_lines)
                and not _turned_down(line_of[e.line_id], metric.key, period, False)
            ]
            if tagged or proven or ours or said:
                cases[metric.key][period] = _Case(tagged, proven, ours, said)

    result: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    review: dict[str, dict[str, list[str]]] = {}
    for line in lines:
        for key, value in line.metrics.items():
            if value.get("by") == "admin":
                result[line.line_id][key] = dict(value)
    for metric in METRICS:
        settled = {p for ln in lines for p in _said_by_admin(ln, metric.key)}
        if metric.choice == SUM:
            chosen, opened = _add_parts(metric, cases[metric.key])
        else:
            single, opened = _choose(metric, cases[metric.key])
            chosen = {p: [e] for p, e in single.items()}
            if metric.by_kind:
                for period, pair in _both_kinds(opened, whole).items():
                    chosen[period] = pair
                    del opened[period]
        chosen = {p: e for p, e in chosen.items() if p not in settled}
        opened = {p: e for p, e in opened.items() if p not in settled}
        for line in lines:
            mine = {
                p: len(entries)
                for p, entries in chosen.items()
                if any(e.line_id == line.line_id for e in entries)
            }
            if not mine:
                continue
            answer = result[line.line_id].get(metric.key)
            result[line.line_id][metric.key] = (
                _also_in(answer, mine)
                if answer
                else _record(line, mine, cases[metric.key])
            )
        if opened:
            open_lines: dict[str, list[str]] = defaultdict(list)
            for period, entries in opened.items():
                for entry in entries:
                    open_lines[entry.line_id].append(period_name(period))
            review[metric.key] = dict(open_lines)
    return MetricPlan(dict(result), review)


def _computed(line: MetricLine, period: PeriodKey) -> bool:
    figure = line.figures.get(period)
    ours = line.rows.get(period[0], ("",))[0].startswith(_OURS)
    return figure is None or figure.calculated or ours


def _also_in(answer: Mapping[str, Any], periods: Iterable[PeriodKey]) -> dict[str, Any]:
    """An admin's record of a line that the rules find in more periods."""
    names = {period_name(p) for p in periods}
    kept = {
        cadence: [n for n in known if n not in names]
        for cadence, known in (answer.get("not_in") or {}).items()
    }
    return {**answer, "not_in": {c: n for c, n in kept.items() if n}}


def _record(
    line: MetricLine, mine: Mapping[PeriodKey, int], cases: Mapping[PeriodKey, _Case]
) -> dict[str, Any]:
    checked = sum(any(e.line_id == line.line_id for e in cases[p].proven) for p in mine)
    ours = all(
        (e := cases[p].ours) is not None and e.line_id == line.line_id for p in mine
    )
    named = any(
        all(e.line_id != line.line_id for e in (*cases[p].tagged, *cases[p].proven))
        and any(e.line_id == line.line_id for e in cases[p].said)
        for p in mine
    )
    status = "proven" if checked else "ours" if ours else "name" if named else "tag"
    record: dict[str, Any] = {
        "by": "rule",
        "status": "sum" if max(mine.values()) > 1 else status,
        "checked": checked,
    }
    not_in: dict[str, list[str]] = defaultdict(list)
    for period in sorted(line.figures):
        if period not in mine:
            not_in[period[0]].append(period_name(period))
    if not_in:
        record["not_in"] = dict(not_in)
    return record
