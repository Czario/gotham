"""The statement with revenue is the income statement, whatever the other is called (D-280)."""

from itertools import permutations
from types import SimpleNamespace

import pytest

from gotham.infrastructure.xbrl.parser import FlexibleXBRLExtractor

OPERATIONS = ("operations", "Condensed Consolidated Statements of Operations")
LOSS = ("closs", "Condensed Consolidated Statements of Comprehensive Loss (Income)")
CORE = ["us-gaap:Revenues", "us-gaap:NetIncomeLoss"]
OTHER = ["us-gaap:NetIncomeLoss", "us-gaap:OtherGains"]


class _Rels:
    def __init__(self, names):
        self.rootConcepts = [SimpleNamespace(qname=n) for n in names]

    def __bool__(self):
        return True

    def fromModelObject(self, _concept):
        return []


def _income_role(roles):
    """``roles``: (uri, title, concepts) in the order of the filing."""
    names = {n for _, _, concepts in roles for n in concepts}
    rels = {uri: _Rels(concepts) for uri, _, concepts in roles}
    model = SimpleNamespace(
        roleTypes={u: [SimpleNamespace(definition=t)] for u, t, _ in roles},
        qnameConcepts={n: SimpleNamespace(qname=n) for n in names},
        relationshipSet=lambda _arc, uri: rels[uri],
    )
    extractor = object.__new__(FlexibleXBRLExtractor)
    extractor.discovered_taxonomies = {"us-gaap"}
    found = extractor._identify_statement_roles_flexible(model)
    return [
        r["role_uri"]
        for r in found.values()
        if r["statement_type"] == "income_statement"
    ]


@pytest.mark.parametrize("order", list(permutations([0, 1])))
def test_the_statement_with_revenue_wins(order):
    roles = [(*LOSS, OTHER), (*OPERATIONS, CORE)]
    assert _income_role([roles[i] for i in order]) == ["operations"]


@pytest.mark.parametrize("order", list(permutations([0, 1])))
def test_without_revenue_the_one_not_named_comprehensive_wins(order):
    roles = [(*LOSS, OTHER), (*OPERATIONS, OTHER)]
    assert _income_role([roles[i] for i in order]) == ["operations"]


def test_a_single_comprehensive_statement_is_still_used():
    assert _income_role([(*LOSS, OTHER)]) == ["closs"]
