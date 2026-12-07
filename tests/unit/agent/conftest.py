"""Filings-graph unit fixtures (F6, D-126).

``hierarchy_router``: the offline router model, with the hierarchy agent
proposing a flat tree of the three income concepts the graph tests use, so a
new company's statement is not blocked by a missing hierarchy.
"""

import pytest

from tests.support.router_model import install_router

FLAT_INCOME_TREE = [
    {"concept": c, "parent": None, "position": i}
    for i, c in enumerate(
        ["us-gaap:Revenues", "us-gaap:CostOfRevenue", "us-gaap:GrossProfit"]
    )
]


@pytest.fixture
def hierarchy_router(monkeypatch):
    return install_router(monkeypatch, {"propose_hierarchy": FLAT_INCOME_TREE})
