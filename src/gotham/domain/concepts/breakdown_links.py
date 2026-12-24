"""Links of breakdown rows that name the wrong total (D-345).

``breakdown_of`` is written when a line is made. Its row can move afterwards, and older
loads took the total from a stored parent id that did not follow the row. The place on
the statement says which total a row splits now, and the figures say when it does not:
some rows stand under a wider total than the one they add up to. Pure: no I/O.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Mapping

from gotham.domain.concepts.line_survivors import build_survivor_map, survivor
from gotham.domain.concepts.row_identity import (
    SEPARATOR,
    ancestor_paths,
    is_polluted_path,
    parent_path_of,
)

__all__ = ["plan_breakdown_links"]

Figures = Mapping[Any, Mapping[Any, float]]


def _is_total(row: Mapping[str, Any]) -> bool:
    return (
        bool(row.get("line_id"))
        and not row.get("dimension_concept")
        and not str(row.get("concept")).startswith("custom:")
    )


def _axes(row: Mapping[str, Any]) -> tuple[str, ...]:
    pairs = str(row.get("dimension_signature") or "").split(SEPARATOR)
    return tuple(pair.partition("=")[0] for pair in pairs)


def _adds_up(parts: list[Mapping[Any, float]], total: Mapping[Any, float]) -> bool:
    """The parts are the total in every period that has the most of them."""
    by_period: dict[Any, list[float]] = defaultdict(list)
    for part in parts:
        for period, value in part.items():
            if total.get(period):
                by_period[period].append(value)
    most = max(map(len, by_period.values()), default=0)
    return bool(most) and all(
        abs(sum(values) - total[period]) <= abs(total[period]) * 0.001
        for period, values in by_period.items()
        if len(values) == most
    )


def _links_of_cadence(
    rows: list[Mapping[str, Any]], figures: Figures, links: Mapping[str, str]
) -> dict[str, str]:
    """``{line_id: line_id of its total}`` as the rows of one cadence show it."""
    placed = [r for r in rows if r.get("path") and not is_polluted_path(r["path"])]
    totals: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in placed:
        if _is_total(row):
            totals[str(row["path"])].append(row)
    figures_of = {
        str(r["line_id"]): figures.get(r["_id"], {}) for r in placed if _is_total(r)
    }
    # rows that stand together, split one axis and name one total
    groups: dict[tuple, list[Mapping[str, Any]]] = defaultdict(list)
    for row in placed:
        if row.get("dimension_concept") and str(row.get("line_id")) in links:
            link = links[str(row["line_id"])]
            groups[parent_path_of(row["path"]), link, _axes(row)].append(row)

    found: dict[str, str] = {}
    for (_, link, _), group in groups.items():
        above = [totals.get(path, []) for path in ancestor_paths(group[0]["path"])]
        if any(str(t["line_id"]) == link for at in above for t in at):
            found.update({str(r["line_id"]): link for r in group})
            continue
        parts = [figures.get(r["_id"], {}) for r in group]
        if _adds_up(parts, figures_of.get(link, {})):
            found.update({str(r["line_id"]): link for r in group})
            continue
        for row in group:
            own = figures.get(row["_id"], {})
            for at in above:
                near = [
                    str(t["line_id"])
                    for t in at
                    if own.keys() & figures.get(t["_id"], {}).keys()
                ]
                if near:
                    # two totals on one path do not say whose part the row is
                    if len(near) == 1:
                        found[str(row["line_id"])] = near[0]
                    break
    return found


def plan_breakdown_links(
    rows: Mapping[str, Iterable[Mapping[str, Any]]],
    lines: Iterable[Mapping[str, Any]],
    figures: Mapping[str, Figures],
) -> dict[str, str]:
    """``{line_id: breakdown_of}`` for the lines of one statement whose link is wrong.

    ``rows`` and ``figures`` (``{row_id: {period: value}}``) are by cadence. A link stays
    when its total stands above the row, when the rows that share it add up to it, when no
    total above has figures for the row's periods, and when the two cadences disagree (a
    row without figures does not count against one that has them).
    A line without a link gets none here.
    """
    docs = list(lines)
    survivors = build_survivor_map(docs)
    links = {
        str(d["line_id"]): survivor(survivors, str(d["breakdown_of"]))
        for d in docs
        if d.get("line_id") and d.get("breakdown_of")
    }
    said: dict[str, set[str]] = defaultdict(set)
    empty: dict[str, set[str]] = defaultdict(set)
    for cadence, own in rows.items():
        docs, held = list(own), figures.get(cadence, {})
        with_figures = {str(r.get("line_id")) for r in docs if held.get(r["_id"])}
        for line_id, total in _links_of_cadence(docs, held, links).items():
            (said if line_id in with_figures else empty)[line_id].add(total)
    # a row without figures only speaks where the other cadence has none either
    for line_id, totals in empty.items():
        said.setdefault(line_id, totals)
    return {
        line_id: next(iter(totals))
        for line_id, totals in said.items()
        if len(totals) == 1 and links[line_id] not in totals
    }
