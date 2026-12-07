"""Characterization: ``domain/concepts/hierarchy.HierarchyManager`` outputs.

Pins the path / order_key assignment, level normalization, validation stats,
orphan and leaf detection and order-key insertion as they are today, so later
moves of the hierarchy code are checked against a recorded answer.
"""

from __future__ import annotations

import json

from gotham.domain.concepts.hierarchy import HierarchyManager
from tests.support.golden import assert_golden_json


def _rows(spec):
    return [
        {"concept": c, "label": c.split(":")[-1], "level": lvl, "order": i}
        for i, (c, lvl) in enumerate(spec)
    ]


LEVELED = _rows(
    [
        ("us-gaap:Revenues", 0),
        ("us-gaap:ProductRevenue", 1),
        ("us-gaap:ServiceRevenue", 1),
        ("us-gaap:SubscriptionRevenue", 2),
        ("us-gaap:CostOfRevenue", 0),
        ("us-gaap:Deep", 3),  # jumps two levels
        ("us-gaap:GrossProfit", 0),
        ("us-gaap:Weird", "x"),  # non-numeric level
    ]
)

PARENTED = [
    {
        "concept": "us-gaap:AssetsCurrent",
        "label": "Total current assets",
        "parent_concept": "us-gaap:Assets",
    },
    {
        "concept": "us-gaap:Cash",
        "label": "Cash",
        "parent_concept": "us-gaap:AssetsCurrent",
    },
    {
        "concept": "us-gaap:Receivables",
        "label": "Receivables",
        "parent_concept": "us-gaap:AssetsCurrent",
    },
    {"concept": "us-gaap:Assets", "label": "Total assets", "parent_concept": None},
    {
        "concept": "us-gaap:Orphan",
        "label": "Orphan",
        "parent_concept": "us-gaap:Missing",
    },
    {"concept": "us-gaap:LoopA", "label": "A", "parent_concept": "us-gaap:LoopB"},
    {"concept": "us-gaap:LoopB", "label": "B", "parent_concept": "us-gaap:LoopA"},
    {
        "concept": "us-gaap:Cash",
        "label": "Cash again",
        "parent_concept": "us-gaap:AssetsCurrent",
    },
]


def _view(items):
    keep = ("concept", "label", "level", "path", "order_key", "parent_path")
    return [{k: it.get(k) for k in keep if k in it} for it in items]


def test_hierarchy_manager_outputs():
    m = HierarchyManager()
    leveled = m.build_hierarchy_data([dict(r) for r in LEVELED])
    parented = m.build_hierarchy_data([dict(r) for r in PARENTED])
    renumbered = m.normalize_hierarchy_levels([dict(r) for r in LEVELED])
    out = {
        "leveled": _view(leveled),
        "parented": _view(parented),
        "renumbered": _view(renumbered),
        "parents": [m.get_parent_path(p) for p in ("", "001", "001.002.003")],
        "lexicographic": [m._get_lexicographic_key(i) for i in (0, 1, 25, 26, 27, 700)],
    }
    assert_golden_json(
        "domain/hierarchy_manager.json", json.loads(json.dumps(out, default=str))
    )


def test_empty_input():
    m = HierarchyManager()
    assert m.build_hierarchy_data([]) == []
