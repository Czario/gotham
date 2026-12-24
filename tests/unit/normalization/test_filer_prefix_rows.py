"""A filer that changes its prefix keeps its breakdown rows (D-217)."""

import mongomock
import pytest
from bson import ObjectId

from gotham.application.normalization.duplicate_breakdowns import (
    merge_duplicate_breakdowns,
)
from gotham.domain.concepts.dimension_axes import same_member
from gotham.domain.concepts.duplicate_breakdowns import (
    SliceRow,
    narrower_duplicates,
    same_slice_pairs,
)
from gotham.domain.concepts.row_identity import slice_key
from gotham.infrastructure.storage.mongo.normalization_repos import ConceptRepository

CIK = "0000000001"
PARENT = ObjectId()


def _sig(prefix):
    return f"productorservice=us-gaap:advertisingmember|segments={prefix}:storesmember"


def test_own_prefixes_are_one_owner_and_standard_ones_are_not():
    assert same_member("old:StoresMember", "new:StoresMember")
    assert not same_member("us-gaap:ServiceMember", "new:ServiceMember")
    assert slice_key(_sig("old")) == slice_key(_sig("new"))
    assert slice_key("a=us-gaap:xmember") != slice_key("a=new:xmember")


def _row(id_, header=None, **values):
    return SliceRow(id_, "p", "s", header, values)


def test_same_slices_merge_without_a_shared_period():
    assert same_slice_pairs([_row(1, a=1.0), _row(2, "h", b=2.0)]) == [(2, 1)]


@pytest.mark.parametrize(
    "rows",
    [
        [_row(1, a=1.0), _row(2, a=9.0)],  # another number for one period
        [_row(1, "h1", a=1.0), _row(2, "h2", b=1.0)],  # two headers
        [SliceRow(1, "p", "s"), SliceRow(2, "q", "s")],  # two line items
        [SliceRow(1, "p", ""), SliceRow(2, "p", "")],  # slice unknown
    ],
)
def test_rows_that_differ_stay_apart(rows):
    assert same_slice_pairs(rows) == []


def test_the_company_stage_joins_two_axis_rows_of_both_prefixes():
    db = mongomock.MongoClient()["d"]
    ids = []
    for prefix, year in (("old", 2020), ("new", 2024)):
        ids.append(ObjectId())
        db.normalized_concepts_annual.insert_one(
            {
                "_id": ids[-1],
                "cik": CIK,
                "statement_type": "income",
                "dimension_concept": True,
                "concept": f"{prefix}:StoresMember",
                "label": "Stores",
                "concept_id": PARENT,
                "path": "001.001",
                "dimension_signature": _sig(prefix),
            }
        )
        db.concept_values_annual.insert_one(
            {
                "concept_id": ids[-1],
                "value": float(year),
                "reporting_period": {
                    "fiscal_year": year,
                    "period_date": f"{year}-12-31",
                },
            }
        )
    assert merge_duplicate_breakdowns(db, CIK, llm=None)["rows_merged"] == 1
    (row,) = db.normalized_concepts_annual.find({})
    assert row["concept"] == "new:StoresMember"  # the newest filing names the row
    assert db.concept_values_annual.count_documents({"concept_id": row["_id"]}) == 2


def _find(rows, header=None, reserved=()):
    col = mongomock.MongoClient()["t"]["c"]
    col.insert_one(
        {
            "_id": PARENT,
            "cik": CIK,
            "statement_type": "income",
            "dimension_concept": False,
            "path": "001",
            "concept": "us-gaap:Revenues",
        }
    )
    for row in rows:
        col.insert_one(
            {
                "cik": CIK,
                "statement_type": "income",
                "dimension_concept": True,
                "path": "001.001",
                "concept": "old:StoresMember",
                "dimension_signature": _sig("old"),
                **row,
            }
        )
    repo = ConceptRepository.__new__(ConceptRepository)
    repo._collection = col
    return repo.find_dimensional_existing(
        CIK,
        "income",
        "segment",
        "new:StoresMember",
        PARENT,
        dimension_signature=_sig("new"),
        parent_header=header,
        reserved_signatures=set(reserved),
    )


def test_a_load_finds_the_row_of_the_old_prefix():
    assert _find([{"path": "001.007"}])["path"] == "001.007"
    assert _find([{"parent_header": "h"}], header=None)["parent_header"] == "h"


def test_a_slice_this_filing_reports_itself_is_not_taken():
    assert _find([{}], reserved=[_sig("old")]) is None


def _ads(id_, slice_, member="ads", **values):
    return SliceRow(id_, "p", slice_, None, values, member)


def test_a_narrower_slice_that_only_repeats_the_wider_one_goes():
    wide = _ads(1, "p=ads", a=1.0, b=2.0, c=3.0)
    assert narrower_duplicates([_ads(2, "p=ads|s=fam", b=2.0, c=3.0), wide]) == [(1, 2)]


@pytest.mark.parametrize(
    "narrow",
    [
        _ads(2, "p=ads|s=fam", b=2.0, c=2.5),  # another number
        _ads(2, "p=ads|s=fam", b=2.0, d=4.0),  # a period only it holds
        _ads(2, "p=ads|s=fam", c=3.0),  # one period proves nothing
        _ads(2, "p=ads|s=fam", member="fam", b=2.0, c=3.0),  # named by the segment
        _ads(2, "p=other|s=fam", b=2.0, c=3.0),  # not inside the wider slice
    ],
)
def test_a_narrower_slice_with_its_own_content_stays(narrow):
    assert narrower_duplicates([_ads(1, "p=ads", a=1.0, b=2.0, c=3.0), narrow]) == []


def test_a_line_given_only_for_one_segment_from_now_on_continues_when_equal():
    """D-286: the figures of both agree where they overlap, and one follows the other."""
    wide = _ads(1, "p=ads", a=1.0, b=2.0, c=3.0)
    assert narrower_duplicates([wide, _ads(2, "p=ads|s=fam", b=2.0, c=3.0, d=4.0)]) == [
        (1, 2)
    ]
    part = _ads(2, "p=ads|s=fam", b=1.0, c=2.0, d=4.0)
    assert narrower_duplicates([wide, part]) == []
    between = SliceRow(3, "p", "p=ads", None, {"a": 1.0, "b": 2.0, "e": 5.0}, "ads")
    inside = _ads(2, "p=ads|s=fam", a=1.0, b=2.0, c=9.0)
    assert narrower_duplicates([between, inside]) == []


def test_the_part_of_a_line_in_one_segment_is_not_the_line(monkeypatch):
    """D-286: neither the tag nor the label makes a part the stored total."""
    db = mongomock.MongoClient()["t"]
    collection = property(lambda self: db.normalized_concepts_annual)
    monkeypatch.setattr(ConceptRepository, "collection", collection)
    repo = ConceptRepository.__new__(ConceptRepository)
    db.normalized_concepts_annual.insert_many(
        [
            {"_id": PARENT, "cik": CIK, "concept": "us-gaap:Revenues", "path": "001"},
            {
                "cik": CIK,
                "statement_type": "income",
                "dimension_concept": True,
                "concept": "us-gaap:ServiceOtherMember",
                "label": "Service, Other",
                "path": "001.001",
                "dimension_signature": "p=us-gaap:serviceothermember",
            },
        ]
    )

    def find(signature):
        return repo.find_dimensional_existing(
            CIK,
            "income",
            "product",
            "us-gaap:ServiceOtherMember",
            PARENT,
            dimension_signature=signature,
            label="Service, Other",
        )

    assert find("p=us-gaap:serviceothermember")
    assert find("p=us-gaap:serviceothermember|s=x:appsmember") is None
