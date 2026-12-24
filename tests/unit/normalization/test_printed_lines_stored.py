"""The end of a load puts stored figures on the line they were printed as (D-322)."""

import mongomock

from gotham.application.normalization.duplicate_breakdowns import (
    merge_duplicate_breakdowns,
)

ACCRUED, OTHER = "Accrued liabilities", "Other long-term liabilities"
TAGS = {
    "line": "us-gaap:AccruedAndOther",
    "second": "us-gaap:Accrued",
    "other": "us-gaap:OtherNoncurrent",
}


def test_swapped_tags_are_put_right_without_loading_again():
    db = mongomock.MongoClient().db
    rows = (("line", "001.001", ACCRUED), ("second", "001.002", ACCRUED))
    for name, path, label in (*rows, ("other", "001.003", OTHER)):
        db.normalized_concepts_quarterly.insert_one(
            {
                "_id": name,
                "cik": "1",
                "statement_type": "cashflow",
                "path": path,
                "concept": TAGS[name],
                "label": label,
                "line_id": f"ln_{name}",
            }
        )
        db.company_lines.insert_one({"cik": "1", "line_id": f"ln_{name}"})
    figures = (
        ("line", 1, 8e6, OTHER, TAGS["line"]),
        ("line", 2, 9e6, OTHER, TAGS["line"]),
        ("line", 3, 5e6, ACCRUED, TAGS["line"]),
        ("line", 4, 6e6, ACCRUED, TAGS["line"]),
        ("second", 1, -87e6, ACCRUED, TAGS["second"]),
        ("second", 2, 96e6, ACCRUED, TAGS["second"]),
    )
    for row, quarter, value, label, tag in figures:
        db.concept_values_quarterly.insert_one(
            {
                "cik": "1",
                "concept_id": row,
                "statement_type": "cashflow",
                "reporting_period": {"fiscal_year": 2018, "quarter": quarter},
                "value": value,
                "reported_label": label,
                "reported_concept": tag,
                "accession_number": f"A{quarter}",
            }
        )
    merge_duplicate_breakdowns(db, "1", None)
    stored = {}
    for doc in db.concept_values_quarterly.find({}):
        period = doc["reporting_period"]["quarter"]
        stored.setdefault(doc["concept_id"], {})[period] = doc["value"]
    assert stored == {
        "line": {1: -87e6, 2: 96e6, 3: 5e6, 4: 6e6},
        "other": {1: 8e6, 2: 9e6},
    }
    assert not db.normalized_concepts_quarterly.find_one({"_id": "second"})
    due = {d["line_id"] for d in db.company_lines.find({"q4_due": True})}
    assert {"ln_line", "ln_other"} <= due
