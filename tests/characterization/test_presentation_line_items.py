"""Pin how Arelle line-item OBJECTS are flattened (sec_presentation_extractor).

`_serialize_line_item_tree` takes dicts or Arelle ``FinancialLineItem``
objects; only the dict form had a test. These pin CURRENT behavior.
"""

from __future__ import annotations

from collections import defaultdict
from types import SimpleNamespace

from core.extractors.sec_presentation_extractor import _serialize_line_item_tree


def _item(concept, **kw):
    return SimpleNamespace(concept_name=concept, **kw)


def _flatten(items):
    nodes: list = []
    comparative = defaultdict(lambda: {"concepts": [], "dimensions": []})
    _serialize_line_item_tree(items, out_nodes=nodes, comparative_by_period=comparative)
    return nodes, comparative


def test_object_items_are_flattened_with_parent_edges():
    child = _item(
        "us-gaap:CostOfRevenue",
        label="Cost of revenue",
        value=-40.0,
        period="2026-06-30",
        level=2,
        order=2.0,
        preferred_label_role="http://www.xbrl.org/2009/role/negatedLabel",
        calculations={
            "summation_parents": [{"concept": "us-gaap:GrossProfit", "weight": -1.0}]
        },
    )
    root = _item(
        "us-gaap:Revenues",
        label="Revenue",
        value=100,
        period="2026-06-30",
        level=1,
        order=1.0,
        children=[child],
    )
    nodes, _ = _flatten([root, _item("")])  # a nameless item is skipped
    assert [n["concept"] for n in nodes] == [
        "us-gaap:Revenues",
        "us-gaap:CostOfRevenue",
    ]
    top, sub = nodes
    assert (top["parent_concept"], top["sec_parent_concept"]) == (None, None)
    assert top["expected_display_sign"] == 1 and top["reading_order"] == 1
    assert sub["parent_concept"] == "us-gaap:Revenues"
    assert sub["sec_parent_concept"] == "us-gaap:Revenues"
    assert sub["calc_parent_concept"] == "us-gaap:GrossProfit"
    assert sub["calc_weight"] == -1.0
    assert sub["is_negated_label"] is True
    assert sub["expected_display_sign"] == -1
    assert (sub["level"], sub["order"], sub["reading_order"]) == (2, 2.0, 2)


def test_object_item_with_no_optional_attributes_gets_defaults():
    nodes, _ = _flatten([_item("us-gaap:Assets")])
    (node,) = nodes
    assert node["label"] == "" and node["value"] is None and node["period"] == ""
    assert (node["level"], node["order"], node["abstract"]) == (0, 0.0, False)
    assert node["dimensional_members"] == [] and node["calculation_children"] == []
    assert node["expected_display_sign"] is None
