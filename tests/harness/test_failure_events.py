"""HAR-10 (D-90): a failure that is degraded instead of raised is recorded."""

from __future__ import annotations

from gotham.harness.tracing import failures
from gotham.harness.tracing.usage import run_context


def test_failure_records_reach_every_sink_with_the_run_id():
    got = []
    remove = failures.add_failure_sink(got.append)
    try:
        with run_context("run-10"):
            rec = failures.record_failure(
                "hierarchy", RuntimeError("mongo down"), degraded=True, ticker="AAPL"
            )
    finally:
        remove()
    assert got == [rec]
    doc = rec.to_doc()
    assert doc["run_id"] == "run-10" and doc["component"] == "hierarchy"
    assert doc["error_type"] == "RuntimeError" and doc["error"] == "mongo down"
    assert doc["degraded"] is True and doc["ticker"] == "AAPL"


def test_without_sinks_failures_are_logged_and_sink_errors_never_raise(caplog):
    with caplog.at_level("WARNING"):
        failures.record_failure("x", ValueError("v"), degraded=False)
    assert "x" in caplog.text and "ValueError" in caplog.text

    def broken(_rec):
        raise RuntimeError("sink down")

    remove = failures.add_failure_sink(broken)
    try:
        failures.record_failure("x", ValueError("v"), degraded=True)
    finally:
        remove()
        remove()  # idempotent
    assert "sink down" in caplog.text


def test_record_failure_caps_long_messages():
    rec = failures.record_failure("x", ValueError("e" * 5000), degraded=True)
    assert len(rec.error) <= failures.MAX_ERROR_CHARS
