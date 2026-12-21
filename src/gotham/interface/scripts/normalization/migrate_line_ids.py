#!/usr/bin/env python3
"""One-time move of the stored data to lasting line ids (D-236, D-240).

For every company, in this order:

1. every concept row gets its ``line_id`` and ``company_lines`` its line, by the same
   code a load uses; a hidden row is remembered as hidden on its line;
2. rows an admin merged before are remembered as merged, so a reload keeps them one;
3. saved charts point at lines: ``selectedConcepts`` becomes ``selectedLines`` and each
   Sankey node gets a ``line_id``. A row is taken only when it is the one row the chart
   can mean. A node without one keeps its name and waits for the user to pick a row; no
   chart is deleted, and each chart as it was is kept in ``bi_charts_before_line_ids``;
4. rows that share a path are moved apart.

A company with a freeze is left alone and listed: unfreeze it and run again. Running
again continues where the last run stopped. Dry-run by default; pass ``--apply`` to
write. Delete this script after the production run.

Usage::

    MONGODB_URI=mongodb://localhost:27017/ DATABASE_NAME=normalize_data \
        python -m gotham.interface.scripts.normalization.migrate_line_ids \
        [--apply] [--cik CIK] [--report report.json]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any, Optional

from pymongo import UpdateOne

from gotham.application.normalization.filing_lines import (
    STATEMENT_TYPES,
    give_unique_paths,
    keep_lines_of_company,
)
from gotham.domain.concepts.company_line import CADENCES, new_line_id
from gotham.domain.concepts.line_survivors import build_survivor_map
from gotham.domain.concepts.row_identity import ancestor_paths, is_polluted_path
from gotham.infrastructure.storage.mongo.client import create_mongo_client
from gotham.infrastructure.storage.mongo.company_lines import (
    COLLECTION,
    MongoCompanyLinesRepo,
)

CHART_BACKUP = "bi_charts_before_line_ids"
#: a growth row of the statement table was saved as ``YoY Growth-us-gaap:Revenues``
_GROWTH = re.compile(r"^((?:YoY|QoQ)[^-:]*)-(.+)$")
#: margins were saved under a name the app made up from the row they were computed from
_MARGIN = re.compile(
    r"^(gross|operating|net|net-interest)-margin-|^(efficiency-ratio)-"
)
_MARGIN_ROWS = {
    "gross": "system:GrossMargin",
    "operating": "system:OperatingMargin",
    "net": "system:NetMargin",
    "net-interest": "system:NetInterestMargin",
    "efficiency-ratio": "system:EfficiencyRatio",
}


class CompanyInMemory:
    """One company's rows and lines; the line code works on it, nothing is written."""

    def __init__(self, db: Any, cik: str):
        self.cik = cik
        self.rows_by_id: dict[str, dict[Any, dict]] = {
            cadence: {
                row["_id"]: row
                for row in db[f"normalized_concepts_{cadence}"].find({"cik": cik})
            }
            for cadence in CADENCES
        }
        self.line_docs: dict[str, dict] = {
            line["line_id"]: line
            for line in db["company_lines"].find({"cik": cik}, {"_id": 0})
        }
        self.row_changes: dict[tuple[str, Any], dict] = defaultdict(dict)
        self.moves: dict[tuple[str, Any], dict] = {}
        self.changed_lines: set[str] = set()

    # -- the port the line code uses ---------------------------------------

    def rows(self, cik: str, statement_type: str, cadence: str) -> list[dict]:
        return [
            row
            for row in self.rows_by_id[cadence].values()
            if row.get("statement_type") == statement_type
        ]

    def lines(self, cik: str, statement_type: str) -> list[dict]:
        return [
            deepcopy(line)
            for line in self.line_docs.values()
            if line.get("statement_type") == statement_type
        ]

    def stamp_row(self, cadence: str, row_id: Any, fields: dict) -> bool:
        self.rows_by_id[cadence][row_id].update(fields)
        self.row_changes[(cadence, row_id)].update(fields)
        return True

    def move_row(self, cadence: str, row_id: Any, fields: dict) -> None:
        self.rows_by_id[cadence][row_id].update(fields)
        self.moves[(cadence, row_id)] = fields

    def save_lines(self, lines: list[dict]) -> None:
        for line in lines:
            self.line_docs[line["line_id"]] = line
            self.changed_lines.add(line["line_id"])

    def change_line(self, line_id: str, field: str, cadence: str, value: Any) -> None:
        line = self.line_docs[line_id]
        if (line.get(field) or {}).get(cadence) != value:
            line[field] = {**(line.get(field) or {}), cadence: value}
            self.changed_lines.add(line_id)

    def set_line_field(self, line_id: str, field: str, value: Any) -> None:
        line = self.line_docs[line_id]
        if line.get(field) != value:
            line[field] = value
            self.changed_lines.add(line_id)

    def add_line_concepts(self, line_id: str, tags: list[str]) -> None:
        line = self.line_docs[line_id]
        existing = list(line.get("concepts") or [])
        added = [t for t in dict.fromkeys(tags) if t and t not in existing]
        if added:
            line["concepts"] = [*existing, *added]
            self.changed_lines.add(line_id)


def _names(row: Mapping[str, Any]) -> list[str]:
    return [str(n) for n in (row.get("concept"), *(row.get("aliases") or [])) if n]


# -- 1. what a line remembers ------------------------------------------------


def remember_hidden(company: CompanyInMemory) -> None:
    for cadence, rows in company.rows_by_id.items():
        for row in rows.values():
            if row.get("hide") and row.get("line_id"):
                company.change_line(row["line_id"], "hidden", cadence, True)


def remember_first_periods(company: CompanyInMemory, db: Any) -> None:
    """The last day of the first filing that reported the row. A filing also carries
    older comparative figures, so its own period is the latest one it reports."""
    figures = {
        cadence: [
            (value.get("concept_id"), value["accession_number"], str(day)[:10])
            for value in db[f"concept_values_{cadence}"].find(
                {"cik": company.cik, "accession_number": {"$nin": [None, ""]}},
                {"concept_id": 1, "accession_number": 1, "reporting_period": 1},
            )
            if (day := (value.get("reporting_period") or {}).get("end_date"))
        ]
        for cadence in CADENCES
    }
    for cadence, values in figures.items():
        filed: dict[str, str] = {}
        for _, accession, day in values:
            filed[accession] = max(day, filed.get(accession, ""))
        first: dict[Any, str] = {}
        for row_id, accession, _ in values:
            first[row_id] = min(filed[accession], first.get(row_id, "9999"))
        for row_id, day in first.items():
            row = company.rows_by_id[cadence].get(row_id)
            line = company.line_docs.get((row or {}).get("line_id") or "")
            if line and not (line.get("first_period") or {}).get(cadence):
                company.change_line(line["line_id"], "first_period", cadence, day)


# -- 2. merges an admin made before ------------------------------------------


def _merged_target_id(
    line: Mapping[str, Any], cadence: Optional[str] = None
) -> Optional[str]:
    """Read target ``line_id`` from either single-value or legacy per-cadence ``merged_into``."""
    mi = line.get("merged_into")
    if not isinstance(mi, Mapping):
        return None
    if mi.get("line_id"):
        return str(mi["line_id"])
    if cadence and isinstance(mi.get(cadence), Mapping) and mi[cadence].get("line_id"):
        return str(mi[cadence]["line_id"])
    for c in CADENCES:
        entry = mi.get(c)
        if isinstance(entry, Mapping) and entry.get("line_id"):
            return str(entry["line_id"])
    return None


def remember_merges(company: CompanyInMemory, db: Any, stats: Counter) -> None:
    seen = set()
    now = datetime.now(UTC)
    existing_cols = set(db.list_collection_names())
    # Read from BOTH collections if both exist (so an empty merge_log never shadows
    # real Production merges in concept_merge_aliases), and skip undone merges.
    merge_cols = [
        name for name in ("merge_log", "concept_merge_aliases") if name in existing_cols
    ]
    active_filter = {
        "cik": company.cik,
        "sourceConcept": {"$exists": True},
        "undone_at": None,
        "undone": {"$ne": True},
    }
    for col_name in merge_cols:
        for merge in db[col_name].find(active_filter):
            source, kept_id = merge["sourceConcept"], merge.get("targetConceptId")
            for cadence, rows in company.rows_by_id.items():
                row = next((r for i, r in rows.items() if str(i) == str(kept_id)), None)
                if row is None or (kept_id, source) in seen:
                    continue
                seen.add((kept_id, source))
                if row.get("concept") == source:
                    continue
                kept = company.line_docs[row["line_id"]]
                own = _line_of_merged(company, kept, source, cadence)
                if own is None:
                    stats["merges_undone_by_a_later_load"] += 1
                    continue
                existing_mi = company.line_docs[own].get("merged_into")
                already_merged = (
                    isinstance(existing_mi, Mapping)
                    and existing_mi.get("line_id") == kept["line_id"]
                    and "annual" not in existing_mi
                    and "quarterly" not in existing_mi
                )
                if not already_merged:
                    company.set_line_field(
                        own,
                        "merged_into",
                        {"line_id": kept["line_id"], "by": "admin", "at": now},
                    )
                    stats["merges_remembered"] += 1
                company.add_line_concepts(
                    kept["line_id"],
                    [source, *(company.line_docs[own].get("concepts") or [])],
                )


def _line_of_merged(
    company: CompanyInMemory, kept: dict, source: str, cadence: str
) -> Optional[str]:
    """The line of a row that was merged away; None when it has a row of its own again."""
    place = {
        k: kept.get(k)
        for k in ("statement_type", "dimension", "breakdown_of", "header")
    }
    if source.endswith("Member") and not kept.get("dimension"):
        # a segment that was merged into the very line it splits
        place.update(dimension=True, breakdown_of=kept["line_id"], header=None)
    candidates = [
        line
        for line_id, line in company.line_docs.items()
        if line_id != kept["line_id"]
        and source in (line.get("concepts") or [])
        and all(line.get(k) == v for k, v in place.items())
    ]
    into = {c["line_id"]: _merged_target_id(c, cadence) for c in candidates}
    here = {r.get("line_id") for r in company.rows_by_id[cadence].values()}
    for line_id in into:
        if into[line_id] == kept["line_id"]:
            return line_id
    if here & set(into):
        return None
    for line_id in into:
        if into[line_id] is None:
            return line_id  # merged away here, but it has a line from the other cadence
    line_id = new_line_id()
    company.save_lines(
        [
            {
                **deepcopy(kept),
                **place,
                "line_id": line_id,
                "concepts": [source],
                "slice": None,
                "hidden": dict.fromkeys(CADENCES, False),
                "merged_into": None,
                "first_period": dict.fromkeys(CADENCES),
                "standard_label": None,
            }
        ]
    )
    return line_id


def normalize_merges(company: CompanyInMemory, stats: Counter) -> None:
    """Convert legacy per-cadence ``merged_into`` and row ``merged_line_ids`` into
    the single-value ``company_lines.merged_into`` shape and propagate absorbed
    concepts onto surviving lines."""
    now = datetime.now(UTC)

    # 1. Fold any existing row.merged_line_ids into company_lines.merged_into
    for rows in company.rows_by_id.values():
        for row in rows.values():
            surv_lid = row.get("line_id")
            if not surv_lid or surv_lid not in company.line_docs:
                continue
            for gone in row.get("merged_line_ids") or []:
                if not gone or gone == surv_lid or gone not in company.line_docs:
                    continue
                existing_mi = company.line_docs[gone].get("merged_into")
                if (
                    isinstance(existing_mi, Mapping)
                    and existing_mi.get("line_id")
                    and "annual" not in existing_mi
                    and "quarterly" not in existing_mi
                ):
                    continue
                company.set_line_field(
                    gone,
                    "merged_into",
                    {"line_id": surv_lid, "by": "admin", "at": now},
                )
                stats["row_merges_migrated"] += 1

    # 2. Convert any legacy per-cadence merged_into dict to single dict | None
    for lid, line in company.line_docs.items():
        mi = line.get("merged_into")
        if isinstance(mi, Mapping) and ("annual" in mi or "quarterly" in mi):
            entries = [
                e
                for e in (mi.get("annual"), mi.get("quarterly"))
                if isinstance(e, Mapping) and e.get("line_id")
            ]
            chosen = next((e for e in entries if e.get("by") == "admin"), None)
            if chosen is None and entries:
                chosen = entries[0]
            if chosen is not None:
                company.set_line_field(
                    lid,
                    "merged_into",
                    {
                        "line_id": str(chosen["line_id"]),
                        "by": str(chosen.get("by") or "admin"),
                        "at": chosen.get("at") or now,
                    },
                )
            else:
                company.set_line_field(lid, "merged_into", None)
            stats["merged_into_normalized"] += 1

    # 2b. Break any merged_into cycles (e.g. A merged into B in annual and B into A in quarterly)
    annual_lids = {
        str(r.get("line_id"))
        for r in company.rows_by_id.get("annual", {}).values()
        if r.get("line_id")
    }
    quarterly_lids = {
        str(r.get("line_id"))
        for r in company.rows_by_id.get("quarterly", {}).values()
        if r.get("line_id")
    }
    processed_in_cycle: set[str] = set()
    for start in sorted(company.line_docs):
        if start in processed_in_cycle:
            continue
        path: list[str] = []
        index_in_path: dict[str, int] = {}
        cur: str | None = start
        while cur and cur in company.line_docs:
            if cur in index_in_path:
                cycle = path[index_in_path[cur] :]
                # Prefer the line that owns an annual row, then quarterly, then deterministic id
                winner = min(
                    cycle,
                    key=lambda lid: (
                        0 if lid in annual_lids else 1,
                        0 if lid in quarterly_lids else 1,
                        lid,
                    ),
                )
                company.set_line_field(winner, "merged_into", None)
                for member in cycle:
                    processed_in_cycle.add(member)
                    if member == winner:
                        continue
                    old_mi = company.line_docs[member].get("merged_into")
                    by = (
                        str(old_mi.get("by") or "admin")
                        if isinstance(old_mi, Mapping)
                        else "admin"
                    )
                    at = old_mi.get("at") or now if isinstance(old_mi, Mapping) else now
                    company.set_line_field(
                        member,
                        "merged_into",
                        {"line_id": winner, "by": by, "at": at},
                    )
                stats["merge_cycles_broken"] += 1
                break
            if cur in processed_in_cycle:
                break
            index_in_path[cur] = len(path)
            path.append(cur)
            mi = company.line_docs[cur].get("merged_into")
            nxt = (
                str(mi.get("line_id"))
                if isinstance(mi, Mapping) and mi.get("line_id")
                else None
            )
            cur = nxt

    # 3. Propagate all absorbed concepts to their final survivor and ensure rows point to survivor
    smap = build_survivor_map(company.line_docs.values())
    for absorbed, surv_lid in smap.items():
        if surv_lid in company.line_docs and absorbed in company.line_docs:
            company.add_line_concepts(
                surv_lid, list(company.line_docs[absorbed].get("concepts") or [])
            )
    if smap:
        for cadence, rows in company.rows_by_id.items():
            for row_id, row in rows.items():
                lid = row.get("line_id")
                if lid and lid in smap:
                    company.stamp_row(cadence, row_id, {"line_id": smap[lid]})


# -- 3. charts ---------------------------------------------------------------


class ChartRows:
    """Finds the one row of a statement a saved chart can mean."""

    def __init__(self, rows: list[dict]):
        visible = [
            r for r in rows if not r.get("hide") and not is_polluted_path(r.get("path"))
        ]
        self.groups = [visible, [r for r in rows if r not in visible]]
        self.by_id = {r["_id"]: r for r in rows}
        self.by_path: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            self.by_path[str(row.get("path") or "")].append(row)

    def _lines_above(self, row: Mapping[str, Any]) -> set[str]:
        """The names of the rows above ``row``, derived purely from ``path``."""
        names: set[str] = set()
        for anc_path in ancestor_paths(row.get("path")):
            for parent in self.by_path.get(anc_path, []):
                names.update(_names(parent))
        return names

    def find(self, wanted: Mapping[str, Any]) -> Optional[dict]:
        concept = wanted.get("concept")
        if not concept:
            return None
        path, order_key = wanted.get("path"), wanted.get("orderKey")
        line = wanted.get("lineConcept")
        margin = _MARGIN.match(str(concept))
        if margin:
            concept = _MARGIN_ROWS[margin[1] or margin[2]]

        def direct(row: dict) -> bool:
            return row.get("concept") == concept

        def renamed(row: dict) -> bool:
            return concept in (row.get("aliases") or [])

        def here(row: dict) -> bool:
            return bool(path) and row.get("path") == path

        def same_line(row: dict) -> bool:
            if line is None:
                return False
            if not line:
                return not row.get("dimension_concept")
            return line in self._lines_above(row)

        steps: list[Callable[[dict], bool]] = [
            lambda r: direct(r) and here(r),
            lambda r: direct(r) and here(r) and r.get("order_key") == order_key,
            lambda r: direct(r) and here(r) and same_line(r),
            lambda r: direct(r) and same_line(r),
            lambda r: renamed(r) and here(r),
            lambda r: renamed(r) and same_line(r),
            direct,
            renamed,
        ]
        for rows in self.groups:
            for step in steps:
                found = [r for r in rows if step(r)]
                if len(found) == 1:
                    return found[0]
        return None


def convert_chart(
    chart: Mapping[str, Any], rows: list[dict]
) -> Optional[tuple[dict, list[str]]]:
    """``(fields to set, what has no row)``; None when the chart must be skipped."""
    settings = chart.get("settings") or {}
    bindings = settings.get("sankeyNodeBindings") or []
    if settings.get("sankeyLinks") and not bindings:
        return None
    finder = ChartRows(rows)
    missing: list[str] = []
    lines: list[dict] = []
    for saved in chart.get("selectedConcepts") or []:
        selector = {"concept": saved} if isinstance(saved, str) else dict(saved)
        growth = _GROWTH.match(str(selector.get("concept") or ""))
        if growth:
            selector["concept"] = growth[2]
        row = finder.find(selector)
        if row is None:
            missing.append(str(selector.get("concept")))
            continue
        line = {"line_id": row["line_id"]}
        if growth:
            line["derived"] = growth[1]
        if line not in lines:
            lines.append(line)
    fields: dict[str, Any] = {"selectedLines": lines}
    if bindings:
        used: set[str] = set()
        nodes = []
        for binding in bindings:
            row = finder.find(binding)
            if row is not None and row["line_id"] in used:
                row = None  # two nodes cannot show one row
            label = binding.get("label") or (row or {}).get("label")
            label = label or binding.get("concept")
            if row is not None:
                used.add(row["line_id"])
            elif binding.get("concept"):
                missing.append(f"node {label}")
            nodes.append(
                {
                    "nodeKey": binding["nodeKey"],
                    "line_id": row["line_id"] if row else "",
                    **({"label": str(label)} if label else {}),
                }
            )
        fields["settings.sankeyNodeBindings"] = nodes
    return fields, missing


def convert_charts(
    company: CompanyInMemory, db: Any, stats: Counter
) -> tuple[list[tuple[dict, dict]], list[dict]]:
    updates, report = [], []
    for chart in db["bi_charts"].find(
        {"cik": company.cik, "selectedLines": {"$exists": False}}
    ):
        statement = chart.get("statement_type") or chart.get("statementType")
        cadence = "annual" if chart.get("periodType") == "annually" else "quarterly"
        rows = company.rows(company.cik, str(statement), cadence)
        result = convert_chart(chart, rows)
        entry = {
            "chart": str(chart["_id"]),
            "name": chart.get("name"),
            "type": chart.get("chartType"),
            "deleted": bool(chart.get("isDeleted")),
            "cik": company.cik,
        }
        if result is None:
            stats["charts_with_links_but_no_nodes"] += 1
            report.append({**entry, "skipped": "run scripts/sankey-repair first"})
            continue
        fields, missing = result
        updates.append((chart, fields))
        stats["charts"] += 1
        if missing:
            stats["charts_to_fix_by_hand"] += 1
            stats["rows_not_found"] += len(missing)
            report.append({**entry, "not_found": missing})
    return updates, report


# -- a company ---------------------------------------------------------------


def migrate_company(db: Any, cik: str, *, apply: bool) -> tuple[Counter, list[dict]]:
    stats: Counter = Counter(companies=1)
    company = CompanyInMemory(db, cik)
    stats["rows_given_an_id"] = keep_lines_of_company(company, cik)
    remember_hidden(company)
    remember_first_periods(company, db)
    remember_merges(company, db, stats)
    normalize_merges(company, stats)
    charts, report = convert_charts(company, db, stats)  # they know the old paths
    stats["rows_moved"] = give_unique_paths(company, cik)
    stats["lines"] = len(company.line_docs)
    for cadence, rows in company.rows_by_id.items():
        others = Counter(
            str(r.get("statement_type")) for r in rows.values() if not r.get("line_id")
        )
        if others:
            stats["rows_of_other_statements"] += others.total()
            report.append({"cik": cik, "cadence": cadence, "other_statements": others})
    if apply:
        _write(db, company, charts)
    return stats, report


def _write(db: Any, company: CompanyInMemory, charts: list[tuple[dict, dict]]) -> None:
    """Stopped halfway, the next run finishes it: paths change last, because the charts
    are found by them."""
    if company.changed_lines:
        db[COLLECTION].bulk_write(
            [
                UpdateOne({"line_id": i}, {"$set": company.line_docs[i]}, upsert=True)
                for i in company.changed_lines
            ],
            ordered=False,
        )
    _write_rows(db, company.row_changes)
    for chart, fields in charts:
        db[CHART_BACKUP].update_one(
            {"_id": chart["_id"]},
            {"$setOnInsert": {"original": chart, "savedAt": datetime.now(UTC)}},
            upsert=True,
        )
        old = {"selectedConcepts": "", "selectedRowIds": "", "selectedRows": ""}
        db["bi_charts"].update_one(
            {"_id": chart["_id"]}, {"$set": fields, "$unset": old}
        )
    _write_rows(db, company.moves)
    for cadence in CADENCES:
        db[f"normalized_concepts_{cadence}"].update_many(
            {
                "cik": company.cik,
                "$or": [
                    {"aliases": {"$exists": True}},
                    {"name_history": {"$exists": True}},
                    {"merged_line_ids": {"$exists": True}},
                    {"parent_path": {"$exists": True}},
                    {"parent_concept": {"$exists": True}},
                    {"parent_concept_id": {"$exists": True}},
                    {"concept_id": {"$exists": True}},
                    {"dimension": {"$exists": True}},
                    {"canonical_concept": {"$exists": True}},
                ],
            },
            {
                "$unset": {
                    "aliases": "",
                    "name_history": "",
                    "merged_line_ids": "",
                    "parent_path": "",
                    "parent_concept": "",
                    "parent_concept_id": "",
                    "concept_id": "",
                    "dimension": "",
                    "canonical_concept": "",
                }
            },
        )


def _write_rows(db: Any, changes: Mapping[tuple[str, Any], dict]) -> None:
    for cadence in CADENCES:
        updates = [
            UpdateOne({"_id": row_id}, {"$set": fields})
            for (of, row_id), fields in changes.items()
            if of == cadence
        ]
        if updates:
            db[f"normalized_concepts_{cadence}"].bulk_write(updates, ordered=False)


def migrate(
    db: Any, *, cik: Optional[str] = None, apply: bool = False, workers: int = 4
) -> tuple[Counter, list[dict]]:
    ciks = {cik} if cik else set()
    if not cik:
        for cadence in CADENCES:
            ciks.update(db[f"normalized_concepts_{cadence}"].distinct("cik"))
        ciks.update(db["bi_charts"].distinct("cik"))
    frozen = set(db["freeze_states"].distinct("scope.cik"))
    total: Counter = Counter(companies_frozen=len(ciks & frozen))
    report: list[dict] = [
        {"cik": c, "skipped": "frozen"} for c in sorted(ciks & frozen)
    ]
    if apply:
        MongoCompanyLinesRepo(db).ensure_indexes()
    with ThreadPoolExecutor(workers) as pool:
        for stats, lines in pool.map(
            lambda c: migrate_company(db, c, apply=apply),
            sorted(c for c in ciks - frozen if c),
        ):
            total.update(stats)
            report.extend(lines)
    return total, report


def verify(db: Any) -> tuple[list[str], list[str]]:
    """``(problems, notes)`` after a run: what a person must look at before deploying.

    A frozen company is a note, not a problem: its rows wait for the next run."""
    frozen = set(db["freeze_states"].distinct("scope.cik"))
    lines = set(db[COLLECTION].distinct("line_id"))
    problems: list[str] = []
    for cadence in CADENCES:
        (
            missing,
            unknown,
            leftover_aliases,
            leftover_merged,
            leftover_parent,
        ) = (
            Counter(),
            Counter(),
            Counter(),
            Counter(),
            Counter(),
        )
        for row in db[f"normalized_concepts_{cadence}"].find(
            {"statement_type": {"$in": list(STATEMENT_TYPES)}},
            {
                "cik": 1,
                "line_id": 1,
                "merged_line_ids": 1,
                "aliases": 1,
                "parent_path": 1,
                "parent_concept": 1,
                "parent_concept_id": 1,
                "concept_id": 1,
                "dimension": 1,
                "canonical_concept": 1,
            },
        ):
            if row.get("cik") in frozen:
                continue
            if "aliases" in row:
                leftover_aliases[row.get("cik")] += 1
            if "merged_line_ids" in row:
                leftover_merged[row.get("cik")] += 1
            if any(
                k in row
                for k in (
                    "parent_path",
                    "parent_concept",
                    "parent_concept_id",
                    "concept_id",
                    "dimension",
                    "canonical_concept",
                )
            ):
                leftover_parent[row.get("cik")] += 1
            if not row.get("line_id"):
                missing[row.get("cik")] += 1
            elif row["line_id"] not in lines:
                unknown[row["line_id"]] += 1
        if leftover_aliases:
            problems.append(
                f"{cadence}: {leftover_aliases.total()} rows still carry aliases ({len(leftover_aliases)} companies)"
            )
        if leftover_merged:
            problems.append(
                f"{cadence}: {leftover_merged.total()} rows still carry merged_line_ids ({len(leftover_merged)} companies)"
            )
        if leftover_parent:
            problems.append(
                f"{cadence}: {leftover_parent.total()} rows still carry parent_path/parent_concept/parent_concept_id/concept_id ({len(leftover_parent)} companies)"
            )
        if missing:
            problems.append(
                f"{cadence}: {missing.total()} rows without a line ({len(missing)} companies)"
            )
        if unknown:
            problems.append(
                f"{cadence}: {unknown.total()} rows name a line that does not exist"
            )
    legacy_merged_into = 0
    missing_merge_targets = 0
    direct_merges: dict[str, str] = {}
    for cl in db[COLLECTION].find(
        {"cik": {"$nin": list(frozen)}}, {"line_id": 1, "merged_into": 1}
    ):
        lid = cl.get("line_id")
        mi = cl.get("merged_into")
        if isinstance(mi, Mapping):
            if "annual" in mi or "quarterly" in mi:
                legacy_merged_into += 1
            elif mi.get("line_id"):
                target = str(mi["line_id"])
                if target not in lines:
                    missing_merge_targets += 1
                elif lid:
                    direct_merges[str(lid)] = target
    cycles = 0
    for start in direct_merges:
        cur = start
        seen = {cur}
        while cur in direct_merges:
            nxt = direct_merges[cur]
            if nxt in seen:
                cycles += 1
                break
            seen.add(nxt)
            cur = nxt
    if legacy_merged_into:
        problems.append(
            f"{legacy_merged_into} company_lines docs still have legacy per-cadence merged_into"
        )
    if missing_merge_targets:
        problems.append(
            f"{missing_merge_targets} company_lines docs point merged_into at a missing line_id"
        )
    if cycles:
        problems.append(f"{cycles} company_lines docs have a cycle in merged_into")
    notes = []
    dangling = old = to_pick = deleted_old = 0
    for chart in db["bi_charts"].find({"cik": {"$nin": list(frozen)}}):
        if "selectedLines" not in chart:
            if chart.get("isDeleted"):
                deleted_old += 1
            else:
                old += 1
            continue
        settings = chart.get("settings") or {}
        wanted = [
            *(chart.get("selectedLines") or []),
            *(settings.get("sankeyNodeBindings") or []),
        ]
        wanted_ids = [w.get("line_id") for w in wanted]
        dangling += sum(1 for i in wanted_ids if i and i not in lines)
        to_pick += (not chart.get("isDeleted")) and "" in wanted_ids
    problems += [f"{old} live charts are still in the old format"] * bool(old)
    problems += [
        f"{dangling} chart entries point at a line that does not exist"
    ] * bool(dangling)
    notes.append(f"{to_pick} live charts have nodes to pick by hand")
    notes.append(f"{deleted_old} deleted charts are still in the old format")
    notes.append(f"{len(frozen)} companies are frozen and were not checked")
    return problems, notes


def require_writable(path: Optional[str]) -> None:
    """Fail before a long run, not after it, when the report cannot be written."""
    if path and not os.path.isdir(os.path.dirname(os.path.abspath(path))):
        raise SystemExit(f"The folder of --report does not exist: {path}")


def main(argv: Optional[list[str]] = None) -> int:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    parser.add_argument(
        "--verify", action="store_true", help="check the result; exit 1 on a problem"
    )
    parser.add_argument("--cik", default=None, help="limit to one CIK")
    parser.add_argument("--report", default=None, help="write the details to this file")
    args = parser.parse_args(argv)
    require_writable(args.report)

    uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
    db_name = os.getenv("DATABASE_NAME", "normalize_data")
    db = create_mongo_client(uri, server_selection_timeout_ms=5000)[db_name]
    if args.verify:
        problems, notes = verify(db)
        print(f"VERIFY line ids on {db_name}")
        for line in notes:
            print(f"  note: {line}")
        for line in problems:
            print(f"  PROBLEM: {line}")
        print("OK" if not problems else "NOT OK")
        return 1 if problems else 0
    print(
        f"{'APPLYING' if args.apply else 'DRY-RUN'} line ids on {db_name}", flush=True
    )
    stats, report = migrate(db, cik=args.cik, apply=args.apply)
    for key in sorted(stats):
        print(f"  {key:32} {stats[key]}")
    if args.report:
        with open(args.report, "w", encoding="utf-8") as out:
            json.dump(report, out, indent=1, default=str)
        print(f"Details: {args.report}")
    if stats["companies_frozen"]:
        print("Frozen companies were left alone: unfreeze them and run again.")
    if not args.apply:
        print("Nothing written. Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
