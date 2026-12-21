"""A same-label line of the same filing is never matched onto another line's row (D-208)."""

import mongomock

from gotham.infrastructure.storage.mongo.normalization_repos import ConceptRepository

CIK = "0000000001"


class _Conn:
    def __init__(self, db):
        self.target_db = db


def _repo(rows):
    db = mongomock.MongoClient()["d"]
    db.c.insert_many(
        [
            {
                "cik": CIK,
                "statement_type": "balancesheet",
                "dimension_concept": False,
                "path": "001",
                **r,
            }
            for r in rows
        ]
    )
    return db, ConceptRepository(_Conn(db), "c")


ASSETS_CURRENT = {
    "concept": "us-gaap:AssetsCurrent",
    "label": "Current assets",
    "path": "001",
}
INVENTORY = {
    "concept": "us-gaap:InventoryNet",
    "label": "Inventory",
    "path": "001.001",
}


def test_accrued_inventory_is_not_the_inventory_asset():
    _, repo = _repo([ASSETS_CURRENT, INVENTORY])
    found = repo.find_existing(
        CIK,
        "balancesheet",
        "rivn:AccruedInventoryCurrent",
        label="Inventory",
        label_parent="us-gaap:AccruedLiabilitiesCurrent",
        reserved_concepts={"us-gaap:InventoryNet", "rivn:AccruedInventoryCurrent"},
    )
    assert found is None


def test_label_under_another_parent_is_not_matched_even_alone():
    _, repo = _repo([ASSETS_CURRENT, INVENTORY])
    assert (
        repo.find_existing(
            CIK,
            "balancesheet",
            "x:Other",
            label="Inventory",
            label_parent="us-gaap:AccruedLiabilitiesCurrent",
        )
        is None
    )


def test_a_renamed_tag_under_the_same_parent_is_still_matched_by_label():
    _, repo = _repo([ASSETS_CURRENT, INVENTORY])
    found = repo.find_existing(
        CIK,
        "balancesheet",
        "x:InventoryNetOfReserves",
        label="Inventory",
        label_parent="us-gaap:AssetsCurrent",
        reserved_concepts={"x:InventoryNetOfReserves"},
    )
    assert found and found["concept"] == "us-gaap:InventoryNet"


def test_a_wrong_alias_between_two_lines_of_the_filing_is_dropped():
    db, repo = _repo(
        [
            {
                "concept": "us-gaap:AccruedLiabilitiesCurrent",
                "label": "Accrued liabilities",
                "path": "002",
            },
            {
                "concept": "rivn:AccruedInventoryCurrent",
                "canonical_concept": "us-gaap:InventoryNet",
                "line_id": "ln_inv",
                "label": "Inventory",
                "path": "002.001",
            },
        ]
    )
    db.company_lines.insert_one(
        {
            "line_id": "ln_inv",
            "cik": CIK,
            "statement_type": "balancesheet",
            "concepts": ["rivn:AccruedInventoryCurrent", "us-gaap:InventoryNet"],
        }
    )
    both = {"us-gaap:InventoryNet", "rivn:AccruedInventoryCurrent"}
    found = repo.find_existing(
        CIK,
        "balancesheet",
        "us-gaap:InventoryNet",
        label="Inventory (Note 6)",
        label_parent="us-gaap:AssetsCurrent",
        reserved_concepts=both,
    )
    assert found is None
    row = db.c.find_one({"concept": "rivn:AccruedInventoryCurrent"})
    line = db.company_lines.find_one({"line_id": "ln_inv"})
    assert "us-gaap:InventoryNet" not in line["concepts"]
    assert row["canonical_concept"] != "us-gaap:InventoryNet"
