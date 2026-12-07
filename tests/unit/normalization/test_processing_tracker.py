"""Pure helpers of the normalization ``DatabaseTracker`` (F3b, D-123).

The tracker moved from the legacy ``data_normalization_service`` package to
``infrastructure/storage/mongo/processing_tracker.py``. These cover its
in-memory logic; the repositories are fakes (no MongoDB).
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from bson import ObjectId

from gotham.infrastructure.storage.mongo.processing_tracker import (
    CompanyProcessingStatus,
    DatabaseTracker,
    ProcessingSummary,
)


class _Cursor(list):
    def sort(self, *a):
        return self


def _tracker(concepts=(), existing=None):
    t = object.__new__(DatabaseTracker)
    t.target_concept_repo = SimpleNamespace(
        find_existing=lambda *a: existing,
        collection=SimpleNamespace(find=lambda q: _Cursor(concepts)),
    )
    t._summary_cache = None
    t._cache_valid = True
    return t


def test_status_and_summary_percentages():
    s = CompanyProcessingStatus("1", 4, 3, {"x"}, set(), set())
    assert not s.is_fully_processed and s.processing_percentage == 75.0
    assert (
        CompanyProcessingStatus("1", 0, 0, set(), set(), set()).processing_percentage
        == 100.0
    )
    assert ProcessingSummary(2, 1, 1, 10, 4, 6).overall_percentage == 40.0
    assert ProcessingSummary(0, 0, 0, 0, 0, 0).overall_percentage == 100.0


def test_statement_identifier_handles_each_period_shape():
    t = _tracker()
    oid = ObjectId()

    def ident(period):
        st = SimpleNamespace(
            company_cik="1", statement_type="income", reporting_period=period, id=oid
        )
        return t._create_statement_identifier(st)

    assert ident(datetime(2024, 3, 31)) == f"1_income_2024-03-31T00:00:00_{oid}"
    assert ident({"$date": "2024-03-31"}) == f"1_income_2024-03-31_{oid}"
    assert ident({"x": 1}) == f"1_income_{{'x': 1}}_{oid}"
    assert ident("Q1") == f"1_income_Q1_{oid}"


def test_concept_lookups_and_summary_default():
    oid = ObjectId()
    assert (
        _tracker(existing={"_id": oid}).get_concept_reference("1", "income", "c") == oid
    )
    assert _tracker(existing={"_id": oid}).check_concept_exists("1", "income", "c")
    assert _tracker().get_concept_reference("1", "income", "c") is None
    assert not _tracker().check_concept_exists("1", "income", "c")
    t = _tracker()
    assert t.get_processing_summary().total_companies == 0
    assert t.get_company_status("1") is None and not t.is_company_processed("1")
    assert t.should_skip_abstract_concept({"abstract": True})
    t._summary_cache = ProcessingSummary(1, 1, 0, 1, 1, 0)
    t.invalidate_cache()
    assert t._summary_cache is None and t._cache_valid is False


def test_hierarchy_position():
    assert _tracker().get_hierarchy_position("1", "income", "c") == "001"
    assert (
        _tracker([{"path": "001.004"}]).get_hierarchy_position("1", "i", "c")
        == "001.005"
    )
    assert _tracker([{}, {}]).get_hierarchy_position("1", "i", "c") == "003"
    assert _tracker([{"path": "a.b"}]).get_hierarchy_position("1", "i", "c") is None
