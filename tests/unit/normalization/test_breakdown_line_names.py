"""Breakdown rows keep the present name of the line they stand under (D-274)."""

import mongomock

from gotham.application.normalization.leftover_rows import name_breakdowns_after_lines

CIK = "0000000001"
OLD, NEW = "us-gaap:CapitalExpendituresIncurredButNotYetPaid", "x:ChangeInLiabilities"


def _row(path, concept, line_id=None, name=None):
    return {
        "cik": CIK,
        "statement_type": "cashflow",
        "path": path,
        "concept": concept,
        "line_id": line_id,
        "dimension_concept": name is not None,
        "concept_name": name,
    }


def test_a_renamed_line_takes_its_breakdown_along():
    db = mongomock.MongoClient().db
    rows = db["normalized_concepts_quarterly"]
    rows.insert_many(
        [
            _row("009", NEW, "ln_change"),
            _row("009.001", "custom:Split"),
            _row("009.001.001", "x:LeaseMember", name=OLD),
            _row("009.001.002", "x:OtherMember", name="x:AnotherLine"),
            _row("019", OLD, "ln_balance"),
            _row("019.001", "x:LeaseMember", name=OLD),
        ]
    )
    db["company_lines"].insert_many(
        [
            {
                "cik": CIK,
                "statement_type": "cashflow",
                "line_id": line_id,
                "concepts": tags,
            }
            for line_id, tags in (("ln_change", [OLD, NEW]), ("ln_balance", [OLD]))
        ]
    )
    assert name_breakdowns_after_lines(db, CIK, "quarterly") == 1
    names = {r["path"]: r["concept_name"] for r in rows.find() if r["concept_name"]}
    assert names == {
        "009.001.001": NEW,
        "009.001.002": "x:AnotherLine",  # never a name of this line
        "019.001": OLD,
    }
