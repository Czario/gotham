#!/usr/bin/env python3
"""One-time move of the saved chart themes from metric names to metric keys (D-242).

A theme stored each style under the name a metric had that day, so renaming the metric
switched the style off. Here every name becomes the ``metric_key`` of its mapping:

1. a name the mapping has now, or had before (``other_labels``), exactly as written;
2. a name of ``OLD_NAMES``: names no mapping remembers any more.

A name neither knows stays as it is and is listed. Of two names for one metric the one
that applies today wins; the other keeps its old name, so no style is lost. Each theme as
it was is kept in ``bi_theme_before_metric_keys``. Running again changes nothing.

Run it after ``merge-mapping-labels`` and ``seed-mappings``. Dry-run by default; pass
``--apply`` to write. Delete this script after the production run.

Usage::

    MONGODB_URI=mongodb://localhost:27017/ DATABASE_NAME=normalize_data \
        python -m gotham.interface.scripts.normalization.migrate_theme_metrics [--apply]
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any, Optional

from gotham.infrastructure.storage.mongo.client import create_mongo_client

THEME_BACKUP = "bi_theme_before_metric_keys"

#: read from the stored rows that carry the name: their tags belong to this one metric
OLD_NAMES = {
    "Revenue": "revenue",
    "Revenues": "revenue",
    "Total Revenue": "revenue",
    "Total Revenues": "revenue",
    "Net Sales": "revenue",
    "Total net sales": "revenue",
    "Cost of Revenue": "cost_of_revenue",
    "Cost of Goods Sold": "cost_of_revenue",
    "Cost of Sales": "cost_of_revenue",
    "Total cost of sales": "cost_of_revenue",
    "Gross Profit": "gross_profit",
    "Operating Income": "operating_income",
    "Operating Income (Loss)": "operating_income",
    "Interest Income": "interest_income",
    "Interest Expense": "interest_expense",
    "Earnings per share": "eps_diluted",
    "Income Tax": "income_tax",
    "Income Tax Expense": "income_tax",
    "Net Income": "net_income",
    "Net Income (Loss) Attributable to Parent": "net_income",
    "Net Income Loss": "net_income",
    "Total Operating Expenses": "operating_expenses",
    "Total operating expenses": "operating_expenses",
    "Income (Loss) from Continuing Operations before Income Taxes, "
    "Noncontrolling Interest": "pretax_income",
    "Income Loss From Continuing Operations Before Income Taxes Extraordinary Items "
    "Noncontrolling Interest": "pretax_income",
    "Income before income taxes": "pretax_income",
    "Income before provision for income taxes": "pretax_income",
    "Research and development": "rd_expense",
    "Research and Development": "rd_expense",
    "Marketing and sales": "selling_and_marketing_expense",
    "Selling And Marketing Expense": "selling_and_marketing_expense",
    "General And Administrative Expense": "sga_expense",
    "General and Administrative": "sga_expense",
    "General and Administrative Expense": "sga_expense",
    "Selling, general and administrative": "sga_expense",
    "Total Assets": "total_assets",
    "Total Liabilities": "total_liabilities",
    "Total Stockholders Equity": "total_equity",
    "Operating Cash Flow": "operating_cash_flow",
    "Free Cash Flow": "free_cash_flow",
}
_PAIRS = {"links": ("source", "target"), "ribbons": ("from", "to")}


class Metrics:
    """Which metric a name in a theme means, and how sure that is (lower is surer)."""

    def __init__(self, mappings: Iterable[Mapping[str, Any]]):
        self.by_name: dict[str, tuple[int, str]] = {}
        keys = set()
        old: dict[str, set[str]] = {}
        for mapping in mappings:
            key = mapping["metric_key"]
            keys.add(key)
            self.by_name[key] = (0, key)
            self.by_name[mapping["standard_label"]] = (1, key)
            for name in mapping.get("other_labels") or []:
                old.setdefault(name, set()).add(key)
        for name, of in old.items():
            if len(of) == 1:
                self.by_name.setdefault(name, (2, next(iter(of))))
        for name, key in OLD_NAMES.items():
            if key in keys:
                self.by_name.setdefault(name, (3, key))

    def key(self, name: str) -> str:
        return self.by_name[name][1] if name in self.by_name else name


def _pair(entry: Mapping[str, Any], ends: tuple[str, str]) -> tuple[str, str]:
    first, second = (
        str(entry.get(f"{end}MetricKey") or entry.get(f"{end}StandardLabel") or "")
        for end in ends
    )
    return first, second


def convert_theme(
    theme: Mapping[str, Any], metrics: Metrics
) -> tuple[dict[str, Any], set[str]]:
    """``(fields to set, names without a metric)``."""
    layout = theme.get("layout") or {}
    styles = {"nodes": theme.get("nodes"), "series": theme.get("series")}
    places = {name: layout.get(name) for name in ("nodePositions", "nodeAnchors")}
    names = [n for record in (*styles.values(), *places.values()) for n in record or {}]
    styled = {name for record in styles.values() for name in record or {}}

    chosen: dict[str, str] = {}
    for name in dict.fromkeys(names):
        if name not in metrics.by_name:
            continue
        rank, key = metrics.by_name[name]
        other = chosen.get(key)
        if other is None or (name not in styled, rank) < (
            other not in styled,
            metrics.by_name[other][0],
        ):
            chosen[key] = name
    renamed = {name: key for key, name in chosen.items()}

    def rename(record: Mapping[str, Any]) -> dict[str, Any]:
        return {renamed.get(name, name): value for name, value in record.items()}

    fields: dict[str, Any] = {
        f: rename(record) for f, record in styles.items() if record
    }
    fields.update(
        {f"layout.{f}": rename(record) for f, record in places.items() if record}
    )
    for field, ends in _PAIRS.items():
        entries = theme.get(field) or []
        pairs = [_pair(entry, ends) for entry in entries]
        names.extend(name for pair in pairs for name in pair)
        taken: set[tuple[str, str]] = set()
        converted = []
        for entry, pair in zip(entries, pairs, strict=True):
            keys = (metrics.key(pair[0]), metrics.key(pair[1]))
            if keys[0] == keys[1] or keys in taken:
                keys = pair  # two names of one metric: the old pair just stays unused
            taken.add(keys)
            style = {
                k: v
                for k, v in entry.items()
                if not k.endswith(("StandardLabel", "MetricKey"))
            }
            named = {f"{end}MetricKey": k for end, k in zip(ends, keys, strict=True)}
            converted.append(named | style)
        if entries:
            fields[field] = converted
    unknown = {
        n for n in names if n and n not in metrics.by_name and not n.startswith("pm:")
    }
    return fields, unknown


def _now(theme: Mapping[str, Any], field: str) -> Any:
    value: Any = theme
    for part in field.split("."):
        value = (value or {}).get(part)
    return value


def migrate(db: Any, *, apply: bool = False) -> tuple[Counter, Counter]:
    """``(counts, names without a metric and in how many live themes)``."""
    from gotham.domain.metrics.catalog import METRICS

    # Merge built-in catalog definitions with any legacy concepts_standard_mapping docs
    # still present on Production (which carry historical ``other_labels``).
    by_key: dict[str, dict[str, Any]] = {
        m.key: {
            "metric_key": m.key,
            "standard_label": m.label,
            "other_labels": [],
            "statement_type": m.statements[0],
            "concepts": list(m.tags),
        }
        for m in METRICS
    }
    if "concepts_standard_mapping" in db.list_collection_names():
        for doc in db["concepts_standard_mapping"].find():
            key = doc.get("metric_key")
            label = doc.get("standard_label")
            if not key:
                continue
            entry = by_key.get(key)
            if entry is None:
                by_key[key] = {
                    "metric_key": key,
                    "standard_label": label or key,
                    "other_labels": list(doc.get("other_labels") or []),
                }
            else:
                extras = list(entry["other_labels"])
                for name in [label, *(doc.get("other_labels") or [])]:
                    if name and name != entry["standard_label"] and name not in extras:
                        extras.append(name)
                entry["other_labels"] = extras

    metrics = Metrics(by_key.values())
    stats: Counter = Counter()
    unknown: Counter = Counter()
    for theme in db["bi_theme"].find():
        stats["themes"] += 1
        fields, names = convert_theme(theme, metrics)
        if not theme.get("isDeleted"):
            unknown.update(names)
        changed = {f: v for f, v in fields.items() if v != _now(theme, f)}
        if not changed:
            continue
        stats["themes_changed"] += 1
        if apply:
            db[THEME_BACKUP].update_one(
                {"_id": theme["_id"]},
                {
                    "$setOnInsert": {
                        "original": deepcopy(theme),
                        "savedAt": datetime.now(UTC),
                    }
                },
                upsert=True,
            )
            db["bi_theme"].update_one({"_id": theme["_id"]}, {"$set": changed})
    return stats, unknown


def main(argv: Optional[list[str]] = None) -> int:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    args = parser.parse_args(argv)

    uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
    db_name = os.getenv("DATABASE_NAME", "normalize_data")
    db = create_mongo_client(uri, server_selection_timeout_ms=5000)[db_name]
    print(f"{'APPLYING' if args.apply else 'DRY-RUN'} theme metrics on {db_name}")
    stats, unknown = migrate(db, apply=args.apply)
    for key in sorted(stats):
        print(f"  {key:20} {stats[key]}")
    print("Names without a metric (live themes that use them):")
    for name, count in unknown.most_common():
        print(f"  {count:4} {name}")
    if not args.apply:
        print("Nothing written. Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
