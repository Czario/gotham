"""The parser adds the note lines of an income statement line (D-215)."""

from types import SimpleNamespace

import pytest

pytest.importorskip("arelle")

from gotham.infrastructure.xbrl.parser_statements import StatementMixin  # noqa: E402

NOTE = "http://x/role/TaxDetails"
PERIODS = (("2025-12-31", "2025-01-01"), ("2024-12-31", "2024-01-01"))


class _Node:
    def __init__(self, name, abstract=False, balance="debit"):
        self.qname, self.isAbstract, self.balance = name, abstract, balance
        self.periodType, self.isMonetary = "duration", not abstract


class _Rels:
    def __init__(self, edges):
        self.modelRelationships = [
            SimpleNamespace(fromModelObject=a, toModelObject=b, linkrole=NOTE)
            for a, b in edges
        ]

    def fromModelObject(self, node):
        return [r for r in self.modelRelationships if r.fromModelObject is node]

    def toModelObject(self, node):
        return [r for r in self.modelRelationships if r.toModelObject is node]


def _fact(node, period, value, decimals="-6"):
    return SimpleNamespace(
        concept=node,
        context=SimpleNamespace(
            qnameDims={},
            isStartEndPeriod=True,
            isInstantPeriod=False,
            endDatetime=period[0],
            startDatetime=period[1],
        ),
        isNumeric=True,
        isNil=False,
        xValue=value,
        decimals=decimals,
    )


class _Parser(StatementMixin):
    def _build_hierarchy_tree(self, model, concept, rels, level=0, **_):
        return _item(concept.qname, level)


def _item(name, level=0):
    return SimpleNamespace(
        concept_name=name,
        abstract=False,
        children=[],
        level=level,
        calculations={},
        parent_concept=None,
    )


def _run(values, *, rounded_total=None):
    top, sub = _Node("x:TaxAbstract", True), _Node("x:CurrentAbstract", True)
    nodes = {n: _Node(n) for n in values}
    edges = [(top, sub), (top, nodes["x:Tax"])]
    edges += [
        (sub if n.startswith("x:Current") else top, nodes[n])
        for n in values
        if n != "x:Tax"
    ]
    facts = [
        _fact(nodes[n], p, v)
        for n, vs in values.items()
        for p, v in zip(PERIODS, vs, strict=True)
    ]
    if rounded_total:
        facts.append(_fact(nodes["x:Tax"], PERIODS[0], rounded_total, "-8"))
    rels = _Rels(edges)
    model = SimpleNamespace(
        facts=facts,
        relationshipSet=lambda *_: rels,
        roleTypes={
            NOTE: [SimpleNamespace(definition="9 - Disclosure - Tax (Details)")]
        },
    )
    face = _item("x:Tax")
    _Parser()._attach_note_components(model, [face], duration=True)
    return face


VALUES = {
    "x:Tax": (120.0, 90.0),
    "x:CurrentFederal": (70.0, 55.0),
    "x:CurrentForeign": (30.0, 25.0),
    "x:Deferred": (20.0, 10.0),
}


def test_parts_in_a_sub_group_become_children_of_the_statement_line():
    face = _run(VALUES)
    assert {c.concept_name for c in face.children} == set(VALUES) - {"x:Tax"}
    parent = face.children[0].calculations["summation_parents"][0]
    assert parent == {"concept": "x:Tax", "weight": 1.0, "source": "note_components"}


def test_the_most_precise_figure_of_a_total_tagged_twice_is_used():
    assert len(_run(VALUES, rounded_total=100.0).children) == 3


def test_lines_that_do_not_add_up_are_not_attached():
    assert _run({**VALUES, "x:Deferred": (35.0, 10.0)}).children == []


def _balance(own_tag, value=317.0, kind="duration"):
    """Taxes of 501 on a balance sheet; the third part of their note is ``own_tag``."""
    top = _Node("x:TaxAbstract", True)
    names = ("us-gaap:Taxes", "us-gaap:Unrecognized", "us-gaap:Interest", own_tag)
    nodes = [_Node(n) for n in names]
    facts = []
    for node, figure in zip(nodes, (501.0, 159.0, 25.0, value), strict=True):
        node.periodType = kind if node.qname == own_tag else "instant"
        fact = _fact(node, PERIODS[0], figure)
        fact.context.isInstantPeriod = node.periodType == "instant"
        fact.context.isStartEndPeriod = not fact.context.isInstantPeriod
        facts.append(fact)
    rels = _Rels([(top, n) for n in nodes])
    definition = SimpleNamespace(definition="9 - Disclosure - Tax (Details)")
    model = SimpleNamespace(
        facts=facts, relationshipSet=lambda *_: rels, roleTypes={NOTE: [definition]}
    )
    face = _item("us-gaap:Taxes")
    _Parser()._attach_note_components(model, [face])
    return {c.concept_name for c in face.children}


def test_a_balance_the_filer_declared_with_a_period_is_a_part_of_the_note():
    """D-340: only the filer's own tag; a standard one with a period is a change."""
    parts = {"us-gaap:Unrecognized", "us-gaap:Interest"}
    assert _balance("abc:TransitionTax") == parts | {"abc:TransitionTax"}
    assert _balance("us-gaap:Additions") == set()
