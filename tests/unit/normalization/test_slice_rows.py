"""Facts sharing a lead member but not the whole slice get rows of their own (D-199)."""

from gotham.application.normalization.service_base import DimensionalConceptInfo


def _fact(plan: str) -> dict:
    return {
        "value": 1.0,
        "dimensions": {
            "RestructuringCostAndReserveAxis": "EmployeeSeveranceMember",
            "RestructuringPlanAxis": plan,
        },
        "dimension_details": {
            "RestructuringCostAndReserveAxis": {
                "axis_qname": "us-gaap:RestructuringCostAndReserveAxis",
                "member_qname": "us-gaap:EmployeeSeveranceMember",
            },
            "RestructuringPlanAxis": {
                "axis_qname": "us-gaap:RestructuringPlanAxis",
                "member_qname": f"x:{plan}",
            },
        },
    }


def test_two_slices_with_one_lead_member_are_two_concepts():
    from unittest.mock import MagicMock

    from gotham.application.normalization.service_segments import SegmentMixin

    svc = MagicMock()
    svc._determine_segment_info = lambda d: SegmentMixin._determine_segment_info(svc, d)
    data = [
        {
            "concept": "us-gaap:RestructuringCharges",
            "dimensional_facts": [_fact("A2022Member"), _fact("A2023Member")],
        }
    ]
    concepts, _ = SegmentMixin._extract_all_dimensional_concepts(svc, data)
    assert len(concepts) == 2
    assert len({c.signature for c in concepts}) == 2
    assert all(isinstance(c, DimensionalConceptInfo) for c in concepts)


def test_a_renamed_member_never_resolves_to_the_row_of_another_reported_slice():
    import mongomock
    from bson import ObjectId

    from gotham.infrastructure.storage.mongo.normalization_repos import (
        ConceptRepository,
    )

    repo = object.__new__(ConceptRepository)
    coll = mongomock.MongoClient().db.c
    repo._collection = coll
    parent = ObjectId()
    coll.insert_one(
        {
            "cik": "1",
            "statement_type": "cashflow",
            "dimension_concept": True,
            "concept": "us-gaap:EmployeeSeveranceMember",
            "concept_id": parent,
            "label": "Employee Severance",
            "path": "001.001",
            "dimension_signature": "plan=x:a2022|type=us-gaap:employeeseverance",
        }
    )
    want = "plan=x:a2023|type=us-gaap:employeeseverance"
    args = ("1", "cashflow", "restructuring", "us-gaap:EmployeeSeveranceMember", parent)
    kw = {"dimension_signature": want, "label": "Employee Severance"}
    # without the other slice reserved, the label fallback reuses the 2022 row
    assert repo.find_dimensional_existing(*args, **kw) is not None
    # with it reserved (the same filing reports it), the 2023 slice gets no row yet
    reserved = {"plan=x:a2022|type=us-gaap:employeeseverance"}
    assert (
        repo.find_dimensional_existing(*args, **kw, reserved_signatures=reserved)
        is None
    )
