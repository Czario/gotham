"""OBS-3 (D-82): run records for every terminal job state."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from gotham.application.reporting.run_records import build_run_record


def test_build_run_record_fields():
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    rec = build_run_record(
        {
            "ticker": "msft",
            "cik": "789019",
            "filing_type": "8-k",
            "load_request_id": 42,
            "attempts": 2,
            "last_error": "ProviderError: 503",
        },
        pipeline="earnings",
        outcome="dead_lettered",
        run_id="abc",
        started=t0,
        ended=t0 + timedelta(seconds=12.5),
    )
    assert rec == {
        "run_id": "abc",
        "pipeline": "earnings",
        "outcome": "dead_lettered",
        "ticker": "MSFT",
        "cik": "789019",
        "form_type": "8-K",
        "accession_number": None,
        "load_request_id": "42",
        "attempts": 2,
        "error": "ProviderError: 503",
        "started": t0,
        "ended": t0 + timedelta(seconds=12.5),
        "duration_s": 12.5,
    }


def test_completed_run_clears_a_stale_error_and_unknown_outcome_is_refused():
    rec = build_run_record(
        {"last_error": "old"},
        pipeline="filings",
        outcome="completed",
        run_id=None,
        error="",
    )
    assert rec["error"] is None and rec["duration_s"] is None and rec["ticker"] is None
    with pytest.raises(ValueError):
        build_run_record({}, pipeline="filings", outcome="saved", run_id=None)


def test_store_run_writes_when_installed_and_never_raises(caplog):
    from gotham.infrastructure.observability.run_store import (
        RUNS_COLLECTION,
        MongoRunStore,
    )
    from gotham.infrastructure.observability.usage_store import (
        TRANSCRIPT_COLLECTION,
        USAGE_COLLECTION,
    )
    from gotham.interface import composition

    class _Coll:
        def __init__(self, fail=False):
            self.docs, self.fail = [], fail

        def insert_one(self, doc):
            if self.fail:
                raise RuntimeError("mongo down")
            self.docs.append(doc)

        def find(self, query, sort=None):
            return [
                d for d in self.docs if all(d.get(k) == v for k, v in query.items())
            ]

    composition.store_run({"ticker": "X"})  # not installed: logged only
    db = {
        RUNS_COLLECTION: _Coll(),
        USAGE_COLLECTION: _Coll(),
        TRANSCRIPT_COLLECTION: _Coll(),
        "agent_failures": _Coll(),
    }
    composition.install_run_records(db)
    try:
        composition.store_run({"ticker": "A", "outcome": "completed"})
        assert list(MongoRunStore(db).find({"ticker": "A"})) == [
            {"ticker": "A", "outcome": "completed"}
        ]
        db[RUNS_COLLECTION].fail = True
        composition.store_run({"ticker": "B"})
    finally:
        composition.remove_run_records()
    assert "run record not stored for B: mongo down" in caplog.text


def test_worker_record_run_builds_and_stores(monkeypatch):
    from gotham.interface import composition
    from gotham.interface.workers.base import record_run

    got = []
    monkeypatch.setattr(composition, "store_run", got.append)
    record_run(
        {"ticker": "t", "attempts": 1},
        pipeline="filings",
        outcome="retrying",
        run_id="r",
    )
    assert (
        got[0]["ticker"] == "T"
        and got[0]["outcome"] == "retrying"
        and got[0]["run_id"] == "r"
    )
