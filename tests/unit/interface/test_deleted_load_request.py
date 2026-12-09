"""A job whose load request was deleted in the admin panel is dropped.

The worker sets the request to "processing" when the job starts; when no
request has that id any more, the job is acknowledged (so it leaves the
queue for good, worker restarts included) and recorded as rejected, without
running the pipeline.
"""

from __future__ import annotations

import pytest
from bson import ObjectId

from gotham.interface.workers import base
from tests.characterization.test_worker_queue_loop import _COMMON, _msg, _setup


class _Result:
    def __init__(self, matched: int) -> None:
        self.matched_count = matched


def _mongo(matched: int | None, *, fail: bool = False):
    class Coll:
        def update_one(self, flt, upd):
            if fail:
                raise RuntimeError("mongo down")
            return None if matched is None else _Result(matched)

    class Mongo:
        def __init__(self, *a, **kw) -> None: ...

        def __enter__(self):
            return self

        def __exit__(self, *a) -> None: ...

        def __getitem__(self, name):
            return {"stock_load_requests": Coll()}

    return Mongo


OID = str(ObjectId(b"123456789012"))


@pytest.mark.parametrize(
    ("payload", "matched", "fail", "expected"),
    [
        ({"load_request_id": OID}, 1, False, True),
        ({"load_request_id": OID}, 0, False, False),
        ({"load_request_id": OID}, None, False, None),
        ({"load_request_id": OID}, 1, True, None),
        ({}, 0, False, None),
    ],
)
def test_status_write_reports_a_deleted_request(payload, matched, fail, expected):
    got = base.update_load_request_status(
        payload, "processing", mongo_client=_mongo(matched, fail=fail)
    )
    assert got is expected


def _run(monkeypatch, w, script, outcomes, argv):
    log = _setup(monkeypatch, w, script, outcomes)
    monkeypatch.setattr(
        w,
        "_update_load_request_status",
        lambda p, s, period_of_report=None: (
            log.append(["status", p.get("ticker"), s]),
            False if p.get("ticker") == "GONE" else True,
        )[1],
    )
    with pytest.raises(KeyboardInterrupt):
        w.main(argv)
    return log


def _check(log, gone_raw, pipeline):
    assert ["ack", gone_raw] in log
    assert ["run", pipeline, "GONE", "rejected", None, False] in log
    assert not any(e[:2] == ["process", "GONE"] for e in log)
    assert any(e[:2] == ["process", "OK"] for e in log)  # the next job still runs


def test_xbrl_worker_drops_a_deleted_request(monkeypatch):
    from gotham.interface.workers import xbrl_worker as w

    class App:
        _last_period_label = "FY2024"

        def cleanup(self) -> None: ...

    monkeypatch.setattr(w, "_build_app", lambda: App())
    gone = _msg(ticker="GONE", form_type="10-K", load_request_id="x")
    log = _run(
        monkeypatch,
        w,
        [gone, _msg(ticker="OK", form_type="10-K", load_request_id="y")],
        {"OK": True},
        [*_COMMON, "--dead-letter-queue", "dlq"],
    )
    _check(log, gone, "filings")


def test_earnings_worker_drops_a_deleted_request(monkeypatch):
    from gotham.interface.workers import earnings_worker as w

    monkeypatch.setattr(w, "build_graph", lambda: "graph")
    monkeypatch.setattr(w, "_cleanup_temporary_filing", lambda p: None)
    gone = _msg(ticker="GONE", form_type="8-K", load_request_id="x")
    log = _run(
        monkeypatch,
        w,
        [gone, _msg(ticker="OK", form_type="8-K", load_request_id="y")],
        {"OK": True},
        [*_COMMON, "--dead-letter-queue", "dlq"],
    )
    _check(log, gone, "earnings")
