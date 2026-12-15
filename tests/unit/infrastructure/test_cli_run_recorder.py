"""The admin's Gotham log view: console output saved per run, masked, never fatal."""

from __future__ import annotations

import io
from typing import Any

import pytest

from gotham.infrastructure.observability import cli_run_recorder as rec
from gotham.infrastructure.observability.cli_run_recorder import (
    OUTPUT_COLLECTION,
    RUNS_COLLECTION,
    CliRunRecorder,
    mask_line,
)
from gotham.interface.cli.progress_ui import ProgressManager, _RecordingConsole


class FakeCollection:
    def __init__(self, fail: bool = False) -> None:
        self.docs: list[dict[str, Any]] = []
        self.fail = fail

    def insert_one(self, doc: dict[str, Any]) -> None:
        if self.fail:
            raise RuntimeError("mongo down")
        self.docs.append(dict(doc))

    def update_one(self, flt: dict[str, Any], upd: dict[str, Any]) -> None:
        if self.fail:
            raise RuntimeError("mongo down")
        for d in self.docs:
            if all(d.get(k) == v for k, v in flt.items()):
                d.update(upd["$set"])

    def create_index(self, *a: Any, **k: Any) -> None:
        if self.fail:
            raise RuntimeError("mongo down")


class FakeDb(dict):
    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail

    def __getitem__(self, name: str) -> FakeCollection:
        if name not in self:
            super().__setitem__(name, FakeCollection(self.fail))
        return super().__getitem__(name)


def make(db: Any) -> CliRunRecorder:
    r = CliRunRecorder(
        db, serial_number="0001", tickers=["META"], command="main --companies META"
    )
    r.start()
    return r


def stored_lines(db: FakeDb) -> list[str]:
    batches = sorted(db[OUTPUT_COLLECTION].docs, key=lambda d: d["seq"])
    return [line for b in batches for line in b["lines"]]


def test_lines_are_stored_in_order_with_sequence_numbers():
    db = FakeDb()
    r = make(db)
    r.add_text("  [source]  a\n  [persist]  b")
    r._flush()
    r.add_text("  [auto-q4]  c")
    r.finish("completed", 0)
    assert stored_lines(db) == ["  [source]  a", "  [persist]  b", "  [auto-q4]  c"]
    assert [b["seq"] for b in db[OUTPUT_COLLECTION].docs] == [0, 2]
    run = db[RUNS_COLLECTION].docs[0]
    assert run["status"] == "completed" and run["line_count"] == 3
    assert run["tickers"] == ["META"] and run["exit_code"] == 0
    assert run["expires_at"] > run["started_at_utc"]


def test_secrets_and_colour_codes_are_masked():
    line = mask_line(
        "\x1b[31mconnect mongodb://user:hunter2@host:27017/db key=sk-abcdef123456\x1b[0m"
    )
    assert "hunter2" not in line and "sk-abcdef" not in line
    assert "\x1b" not in line
    db = FakeDb()
    r = make(db)
    r.add_text("redis://:pw@h")  # no user: still not stored with the password
    r.finish()
    assert stored_lines(db) == ["redis://:[REDACTED]@h"]


def test_long_line_is_cut():
    assert len(mask_line("x" * 10_000)) == rec.MAX_LINE_CHARS


def test_size_limit_drops_lines_but_keeps_run_summary(monkeypatch):
    monkeypatch.setattr(rec, "MAX_OUTPUT_BYTES", 50)
    db = FakeDb()
    r = make(db)
    for i in range(20):
        r.add_text(f"line number {i}")
    r.add_text("RUN SUMMARY  #1  |  META")
    r.finish()
    lines = stored_lines(db)
    assert any("truncated" in x for x in lines)
    assert lines[-1].startswith("RUN SUMMARY")
    assert len(lines) < 20
    assert db[RUNS_COLLECTION].docs[0]["truncated"] is True


def test_progress_is_one_value_on_the_run():
    db = FakeDb()
    r = make(db)
    r.set_progress("META   Loading filings", 3, 10)
    r._flush()
    assert db[RUNS_COLLECTION].docs[0]["progress"] == {
        "description": "META   Loading filings",
        "completed": 3,
        "total": 10,
    }
    r.finish("failed", 1)
    run = db[RUNS_COLLECTION].docs[0]
    assert run["progress"] is None and run["status"] == "failed"


def test_database_error_turns_recording_off_without_raising():
    r = make(FakeDb(fail=True))
    r.add_text("hello")
    r.finish("completed")  # must not raise


def test_flush_error_after_start_does_not_raise():
    db = FakeDb()
    r = make(db)
    db[OUTPUT_COLLECTION].fail = True
    r.add_text("hello")
    r._flush()
    r.add_text("more")  # recording is off now: ignored
    r.finish()
    assert r._enabled is False


def test_no_database_records_nothing():
    r = make(None)
    r.add_text("x")
    r.finish()


def test_console_prints_reach_the_sink_as_plain_text():
    seen: list[str] = []
    console = _RecordingConsole(file=io.StringIO(), highlight=False, soft_wrap=True)
    console.sink = seen.append
    pm = ProgressManager(console=console)
    pm.status("  [persist]  ✓ income written")
    pm.error("boom")
    pm.summary("RUN SUMMARY", [("Ticker", "META")])
    text = "".join(seen)
    assert "[persist]  ✓ income written" in text
    assert "boom" in text and "\x1b" not in text
    assert "RUN SUMMARY" in text and "META" in text


def test_progress_sink_gets_the_company_bar():
    got: list[tuple[str, int, int]] = []
    pm = ProgressManager(console=_RecordingConsole(file=io.StringIO()))
    pm.progress_sink = lambda d, c, t: got.append((d, c, t))
    pm.start_companies(2)
    pm.set_current_company("META", 1)
    pm.advance_company("META", 1, 0, 0)
    pm.close_all()
    assert got and got[-1][2] == 2 and "META" in got[-1][0]


def test_sink_failure_never_breaks_the_console():
    console = _RecordingConsole(file=io.StringIO())

    def bad(_: str) -> None:
        raise RuntimeError("x")

    console.sink = bad
    console.print("still prints", markup=False)


@pytest.mark.parametrize("flag", [True])
def test_dry_run_is_not_recorded(flag):
    import argparse

    from gotham.interface.cli.cli_setup import start_run_recording

    args = argparse.Namespace(dry_run=flag)
    assert start_run_recording(args, [], object(), ProgressManager()) is None


def test_worker_progress_manager_prints_like_the_cli_and_records() -> None:
    from gotham.interface.workers.xbrl_worker import WorkerProgressManager

    class Pub:
        def __init__(self) -> None:
            self.sent: list[tuple[str, str]] = []

        def publish(self, node: str, message: str, **kw: Any) -> None:
            self.sent.append((node, message))

    db = FakeDb()
    recorder = CliRunRecorder(
        db, serial_number="0001", tickers=["AAPL"], command="worker AAPL 10-K"
    )
    recorder.start()
    pm = WorkerProgressManager(Pub(), "AAPL")  # type: ignore[arg-type]
    assert isinstance(pm.console, _RecordingConsole)
    pm.console.sink = recorder.add_text
    pm.status("  [source]  revenue from XBRL")
    pm.error("boom")
    recorder.finish("completed", 0)
    lines = [ln for d in db[OUTPUT_COLLECTION].docs for ln in d["lines"]]
    assert lines == ["[source]  revenue from XBRL", "boom"] or lines == [
        "  [source]  revenue from XBRL",
        "boom",
    ]
