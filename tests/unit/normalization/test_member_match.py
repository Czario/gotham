"""A re-tagged or renamed breakdown member reuses its stored row (D-212)."""

from __future__ import annotations

from types import SimpleNamespace

import mongomock
from bson import ObjectId

from gotham.application.normalization.member_match import pick_same_member
from gotham.application.normalization.service_dimensions import (
    DimensionalMixin,
    _member_row_label,
)
from gotham.infrastructure.storage.mongo.normalization_repos import ConceptRepository

CIK = "0000000001"
PARENT = ObjectId()
HEADER = "custom:RevenueSegmentSegmentation"
SEGMENT = "statementbusinesssegments=us-gaap:governmentmember"
CUSTOMER = (
    "accountsnotesloansandfinancingreceivablesbylegalentityofcounterpartytype"
    "=us-gaap:governmentmember"
)


class _Llm:
    def __init__(self, answer: str):
        self.answer = answer
        self.prompts: list[str] = []

    def invoke(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.answer


def _repo(*rows: dict) -> ConceptRepository:
    col = mongomock.MongoClient()["t"]["c"]
    for row in rows:
        col.insert_one(
            {
                "cik": CIK,
                "statement_type": "income",
                "dimension_concept": True,
                "concept_id": PARENT,
                "parent_header": HEADER,
                "path": "001.001.001",
                **row,
            }
        )
    repo = ConceptRepository.__new__(ConceptRepository)
    repo._collection = col
    return repo


def _find(repo: ConceptRepository, reserved=()) -> dict | None:
    return repo.find_dimensional_existing(
        CIK,
        "income",
        "customer",
        "us-gaap:GovernmentMember",
        PARENT,
        dimension_signature=CUSTOMER,
        parent_header=HEADER,
        reserved_signatures=set(reserved),
    )


def test_the_same_member_on_another_axis_is_found_by_name_without_a_label():
    repo = _repo(
        {
            "concept": "us-gaap:GovernmentMember",
            "label": "Gov",
            "dimension_signature": SEGMENT,
        }
    )
    hit = _find(repo)
    assert hit is not None and hit["dimension_signature"] == SEGMENT


def test_a_slice_the_filing_reports_itself_is_not_taken():
    repo = _repo(
        {"concept": "us-gaap:GovernmentMember", "dimension_signature": SEGMENT}
    )
    assert _find(repo, reserved=[SEGMENT]) is None


def test_the_lookup_label_is_the_label_a_new_row_gets():
    data = {
        "dimension_details": {
            "ConsolidationItemsAxis": {
                "member_qname": "us-gaap:OperatingSegmentsMember"
            },
            "StatementBusinessSegmentsAxis": {
                "member_qname": "us-gaap:GovernmentMember",
                "member_label": "Government",
            },
        }
    }
    assert _member_row_label("us-gaap:GovernmentMember", data) == "Government"


def test_the_llm_answer_is_used_only_when_it_is_sure():
    rows = [{"concept": "us-gaap:GovernmentMember", "label": "Government"}]
    ask = dict(
        parent_label="Revenue",
        member="x:GovernmentOperatingSegmentMember",
        label="Government Operating",
        signature="statementbusinesssegments=x:governmentoperatingsegmentmember",
        candidates=rows,
    )
    assert (
        pick_same_member(_Llm('{"index": 0, "confidence": "high"}'), **ask) == rows[0]
    )
    assert pick_same_member(_Llm('{"index": 0, "confidence": "low"}'), **ask) is None
    assert (
        pick_same_member(_Llm('{"index": null, "confidence": "high"}'), **ask) is None
    )
    assert pick_same_member(_Llm('{"index": 5, "confidence": "high"}'), **ask) is None
    assert pick_same_member(_Llm("not json"), **ask) is None


def test_the_llm_sees_only_single_axis_rows_this_filing_does_not_report():
    repo = _repo(
        {
            "concept": "us-gaap:GovernmentMember",
            "label": "Government",
            "dimension_signature": SEGMENT,
        },
        {
            "concept": "x:CommercialMember",
            "label": "Commercial",
            "dimension_signature": "statementbusinesssegments=x:commercialmember",
        },
        {
            "concept": "x:OtherMember",
            "label": "Other",
            "dimension_signature": "a=x:othermember|b=x:y",
        },
        {
            "_id": PARENT,
            "concept": "us-gaap:Revenues",
            "label": "Revenue",
            "path": "001",
            "dimension_concept": False,
        },
    )
    llm = _Llm('{"index": 0, "confidence": "high"}')
    service = DimensionalMixin.__new__(DimensionalMixin)
    service.__dict__["_member_llm_client"] = llm
    found = service._llm_same_member(
        SimpleNamespace(collection=repo.collection),
        CIK,
        "income",
        PARENT,
        HEADER,
        "x:GovernmentOperatingSegmentMember",
        "Government Operating",
        "statementbusinesssegments=x:governmentoperatingsegmentmember",
        {"statementbusinesssegments=x:commercialmember"},
    )
    assert found is not None and found["concept"] == "us-gaap:GovernmentMember"
    (prompt,) = llm.prompts
    assert "Revenue" in prompt and "x:CommercialMember" not in prompt
    assert "x:OtherMember" not in prompt


def test_the_company_merge_keeps_the_dropped_rows_aliases():
    from gotham.application.normalization.duplicate_breakdowns import (
        merge_duplicate_breakdowns,
    )

    db = mongomock.MongoClient()["t"]
    common = {
        "cik": CIK,
        "statement_type": "income",
        "dimension_concept": True,
        "concept_id": PARENT,
    }
    keep = db.normalized_concepts_annual.insert_one(
        {
            **common,
            "concept": "x:GovernmentMember",
            "path": "001.001",
            "dimensions": {"StatementBusinessSegmentsAxis": "x:GovernmentMember"},
        }
    ).inserted_id
    drop = db.normalized_concepts_annual.insert_one(
        {
            **common,
            "concept": "x:GovernmentMember",
            "aliases": ["x:OldGovMember"],
            "path": "001.002",
            "dimensions": {"CustomerAxis": "x:GovernmentMember"},
        }
    ).inserted_id
    for cid in (keep, drop):
        db.concept_values_annual.insert_one(
            {"concept_id": cid, "value": 5.0, "reporting_period": {"fiscal_year": 2024}}
        )

    assert merge_duplicate_breakdowns(db, CIK)["rows_merged"] == 1
    kept = db.normalized_concepts_annual.find_one({"_id": keep})
    assert "aliases" not in kept
    assert db.normalized_concepts_annual.find_one({"_id": drop}) is None


def _two_names_same_numbers():
    db = mongomock.MongoClient()["t"]
    common = {
        "cik": CIK,
        "statement_type": "income",
        "dimension_concept": True,
        "concept_id": PARENT,
    }
    db.normalized_concepts_annual.insert_one(
        {"_id": PARENT, "cik": CIK, "concept": "us-gaap:Revenues", "label": "Revenue"}
    )
    old = db.normalized_concepts_annual.insert_one(
        {
            **common,
            "concept": "us-gaap:GovernmentMember",
            "label": "Government",
            "path": "001.001",
            "dimensions": {"CustomerAxis": "us-gaap:GovernmentMember"},
        }
    ).inserted_id
    new = db.normalized_concepts_annual.insert_one(
        {
            **common,
            "concept": "x:GovernmentOperatingSegmentMember",
            "label": "Government Operating",
            "path": "001.002",
            "dimensions": {
                "StatementBusinessSegmentsAxis": "x:GovernmentOperatingSegmentMember"
            },
        }
    ).inserted_id
    for cid, years in ((old, (2020, 2021, 2022)), (new, (2022,))):
        for year in years:
            db.concept_values_annual.insert_one(
                {
                    "concept_id": cid,
                    "value": float(year),
                    "reporting_period": {
                        "fiscal_year": year,
                        "period_date": f"{year}-12-31",
                    },
                }
            )
    return db, old, new


def test_differently_named_members_with_the_same_numbers_merge_when_the_llm_agrees():
    from gotham.application.normalization.duplicate_breakdowns import (
        merge_duplicate_breakdowns,
    )

    db, old, new = _two_names_same_numbers()
    llm = _Llm('{"index": 0, "confidence": "high"}')
    assert merge_duplicate_breakdowns(db, CIK, llm=llm)["rows_merged"] == 1
    # the 2022 member is the newest: its name and label are the row's own
    kept = db.normalized_concepts_annual.find_one({"_id": old})
    assert kept["concept"] == "x:GovernmentOperatingSegmentMember"
    assert kept["label"] == "Government Operating"
    assert "aliases" not in kept
    assert db.normalized_concepts_annual.find_one({"_id": new}) is None


def test_differently_named_members_stay_apart_without_the_llm():
    from gotham.application.normalization.duplicate_breakdowns import (
        merge_duplicate_breakdowns,
    )

    db, _, _ = _two_names_same_numbers()
    assert merge_duplicate_breakdowns(db, CIK, llm=None)["rows_merged"] == 0
    no = _Llm('{"index": null, "confidence": "high"}')
    assert merge_duplicate_breakdowns(db, CIK, llm=no)["rows_merged"] == 0


def _find_in(repo, header, signature=SEGMENT, reserved=()):
    return repo.find_dimensional_existing(
        CIK,
        "income",
        "business_segment",
        "pltr:CommercialMember",
        PARENT,
        dimension_signature=signature,
        parent_header=header,
        reserved_signatures=set(reserved),
    )


def test_a_member_without_a_header_finds_the_same_slice_stored_under_one():
    repo = _repo({"concept": "pltr:CommercialMember", "dimension_signature": SEGMENT})
    assert _find_in(repo, None)["parent_header"] == HEADER


def test_a_member_with_a_header_finds_the_same_slice_stored_without_one():
    repo = _repo(
        {
            "concept": "pltr:CommercialMember",
            "dimension_signature": SEGMENT,
            "parent_header": None,
        }
    )
    assert _find_in(repo, HEADER) is not None


def test_a_member_stored_under_two_headers_is_not_guessed():
    repo = _repo(
        {"concept": "pltr:CommercialMember", "dimension_signature": SEGMENT},
        {
            "concept": "pltr:CommercialMember",
            "dimension_signature": SEGMENT,
            "parent_header": "custom:Other",
            "path": "001.002.001",
        },
    )
    assert _find_in(repo, None) is None


def test_another_slice_is_never_taken_by_the_header_rule():
    repo = _repo({"concept": "pltr:CommercialMember", "dimension_signature": SEGMENT})
    assert _find_in(repo, None, signature="customer=pltr:commercialmember") is None


def test_a_multi_axis_row_is_described_by_its_own_member():
    from gotham.application.normalization.service_dimensions import (
        _primary_axis_details,
    )

    items = {"member_qname": "us-gaap:OperatingSegmentsMember", "n": 1}
    cloud = {"member_qname": "CloudMember", "n": 2}
    details = {"ConsolidationItemsAxis": items, "SegmentsAxis": cloud}
    assert _primary_axis_details("CloudMember", details) is cloud
    assert _primary_axis_details("Revenues_CloudMember", details) is cloud
    assert _primary_axis_details("OtherMember", details) is items  # the first one
    assert _primary_axis_details("CloudMember", {"SegmentsAxis": "text"}) == {}
    assert _primary_axis_details("CloudMember", None) == {}
