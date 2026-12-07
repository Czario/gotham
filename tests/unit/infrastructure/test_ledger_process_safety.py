"""CONC-3 (D-105): the JSONL ledgers are process-safe and resume is versioned.

* Lines from several processes never interleave (one O_APPEND write per
  line under an exclusive file lock).
* The resume index sees saves recorded by other processes (it reads new
  complete lines on every query, never a half-written one).
* A filing counts as saved only for the pipeline version that saved it.
"""

from __future__ import annotations

import json
import multiprocessing as mp

import pytest

from gotham.infrastructure.observability import session_ledger as sl
from gotham.infrastructure.observability.audit_log import AuditLog
from gotham.infrastructure.observability.session_ledger import RunSession

BIG = "x" * 40_000  # well past one buffered write: forces several syscalls


def _session_writer(path: str, worker: int, n: int) -> None:
    session = RunSession(path)
    for i in range(n):
        session.record("filing", accession_number=f"{worker}-{i}", blob=BIG)


def _audit_writer(path: str, worker: int, n: int) -> None:
    log = AuditLog(path)
    for i in range(n):
        log.emit("call", message=f"{worker}-{i}", blob=BIG)


@pytest.mark.parametrize("writer", [_session_writer, _audit_writer])
def test_lines_from_several_processes_never_interleave(tmp_path, writer):
    path = str(tmp_path / "ledger.jsonl")
    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=writer, args=(path, w, 40)) for w in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    lines = (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 160
    records = [json.loads(line) for line in lines]  # every line whole
    assert all(r["blob"] == BIG for r in records)


def test_resume_sees_a_save_recorded_by_another_process(tmp_path):
    path = tmp_path / "session.jsonl"
    mine = RunSession(path)
    assert not mine.is_saved("0001-24-000001")  # index loaded, empty
    RunSession(path).record_filing(  # another process
        cik="320193", accession_number="0001-24-000001", status="saved"
    )
    assert mine.is_saved("0001-24-000001")
    assert mine.saved_accessions() == {"0001-24-000001"}


def test_a_half_written_last_line_is_read_once_complete(tmp_path):
    path = tmp_path / "session.jsonl"
    mine = RunSession(path)
    entry = {
        "event": "filing",
        "accession_number": "A1",
        "status": "saved",
        "resume_version": sl.resume_version(),
    }
    line = json.dumps(entry)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line[:20])
    assert not mine.is_saved("A1")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line[20:] + "\n")
    assert mine.is_saved("A1")


def test_own_writes_are_indexed_once(tmp_path):
    mine = RunSession(tmp_path / "session.jsonl")
    mine.record_filing(cik="1", accession_number="A1", status="failed")
    mine.record_filing(cik="1", accession_number="A1", status="saved")
    assert mine.latest_status("A1") == "saved" and mine.is_saved("A1")


# ── versioned resume ─────────────────────────────────────────────────────────


def test_filing_records_carry_the_resume_version(tmp_path):
    entry = RunSession(tmp_path / "s.jsonl").record_filing(
        cik="1", accession_number="A1", status="saved"
    )
    assert entry["resume_version"] == sl.resume_version()
    assert len(sl.resume_version()) == 16


@pytest.mark.parametrize(
    ("version", "saved"),
    [("current", True), ("0123456789abcdef", False), (None, False)],
)
def test_only_a_save_by_this_pipeline_version_is_skipped(tmp_path, version, saved):
    path = tmp_path / "session.jsonl"
    entry = {"event": "filing", "accession_number": "A1", "status": "saved"}
    if version == "current":
        entry["resume_version"] = sl.resume_version()
    elif version:
        entry["resume_version"] = version
    path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    session = RunSession(path)
    assert session.is_saved("A1") is saved
    assert session.latest_status("A1") == "saved"  # status itself is kept


def test_resume_version_follows_the_pipeline_source(monkeypatch, tmp_path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "prompts.py").write_text("SYSTEM = 'a'\n")
    first = sl._digest_sources([pkg])
    (pkg / "prompts.py").write_text("SYSTEM = 'b'\n")
    assert sl._digest_sources([pkg]) != first


# ── best effort and odd files ────────────────────────────────────────────────


def _fail_append(*_a, **_k):
    raise OSError("disk full")


def test_a_failed_session_write_is_logged_not_raised(tmp_path, monkeypatch, caplog):
    from gotham.infrastructure.observability import jsonl_session_service as jss

    # C8c: the ledger writes through its ADK session service
    monkeypatch.setattr(jss, "append_line", _fail_append)
    entry = RunSession(tmp_path / "s.jsonl").record("company", cik="1")
    assert entry["event"] == "company"
    assert "session write failed" in caplog.text


def test_a_failed_audit_write_is_logged_not_raised(tmp_path, monkeypatch, caplog):
    from gotham.infrastructure.observability import audit_log

    monkeypatch.setattr(audit_log, "append_line", _fail_append)
    assert AuditLog(tmp_path / "a.jsonl").emit("call", message="m")["event"] == "call"
    assert "audit write failed" in caplog.text


def test_corrupt_lines_are_skipped_by_the_index(tmp_path):
    path = tmp_path / "session.jsonl"
    good = {
        "accession_number": "A1",
        "status": "saved",
        "resume_version": sl.resume_version(),
    }
    path.write_text("not json\n" + json.dumps(good) + "\n", encoding="utf-8")
    assert RunSession(path).is_saved("A1")


def test_a_replaced_ledger_rebuilds_the_index(tmp_path):
    path = tmp_path / "session.jsonl"
    mine = RunSession(path)
    mine.record_filing(cik="1", accession_number="A1", status="saved")
    mine.record_filing(cik="1", accession_number="A2", status="saved")
    assert mine.saved_accessions() == {"A1", "A2"}
    path.write_text("", encoding="utf-8")  # rotated away
    RunSession(path).record_filing(cik="1", accession_number="B1", status="failed")
    assert mine.saved_accessions() == set()
    assert mine.latest_status("B1") == "failed"


def test_reading_a_missing_ledger(tmp_path):
    from gotham.infrastructure.observability.jsonl import read_complete_lines

    assert read_complete_lines(tmp_path / "none.jsonl", 10) == ([], 0)
    assert RunSession(tmp_path / "none.jsonl").latest_status("A1") is None
