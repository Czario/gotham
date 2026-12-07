"""Pure helpers of the normalization ``DatabaseTracker`` (F3b, D-123).

The tracker moved from the legacy ``data_normalization_service`` package to
``infrastructure/storage/mongo/processing_tracker.py``. These cover its
in-memory logic; the repositories are fakes (no MongoDB).
"""

from __future__ import annotations

from types import SimpleNamespace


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


def test_summary_and_status_default_to_empty():
    t = _tracker()
    assert t.get_processing_summary().total_companies == 0
    assert t.get_company_status("1") is None


def test_log_summary_close_and_noop_mark(caplog):
    import logging

    t = _tracker()
    t._summary_cache = ProcessingSummary(3, 1, 1, 10, 4, 6)
    closed = []
    t.source_connection = SimpleNamespace(close=lambda: closed.append("s"))
    t.target_connection = SimpleNamespace(close=lambda: closed.append("t"))
    with caplog.at_level(logging.INFO):
        t.log_summary()
    assert "Unprocessed Companies: 1" in caplog.text
    assert "Overall Progress: 40.00%" in caplog.text
    assert t.mark_statement_processed(object()) is None
    t.close()
    assert closed == ["s", "t"]
