"""OBS-4 (D-107): logs are rotated, quiet at INFO, and complete in the run log.

* ``audit.jsonl`` rotates by size (``AGENT_AUDIT_MAX_BYTES``, 5 backups);
  rotation happens inside the locked append, so no line is lost or split.
* The curl transport trace is DEBUG, not INFO.
* Status loggers still print once to the console, and now also reach the
  root logger's file handlers (the per-run log file).
"""

from __future__ import annotations

import json
import logging

import pytest

from gotham.infrastructure.observability.jsonl import append_line


# ── rotation ────────────────────────────────────────────────────────────────


def test_append_rotates_past_the_size_limit(tmp_path):
    path = tmp_path / "audit.jsonl"
    for i in range(10):
        append_line(
            path, json.dumps({"i": i, "pad": "x" * 80}), max_bytes=300, backups=2
        )
    current = path.read_text().splitlines()
    first = (tmp_path / "audit.jsonl.1").read_text().splitlines()
    second = (tmp_path / "audit.jsonl.2").read_text().splitlines()
    assert not (tmp_path / "audit.jsonl.3").exists()  # only 2 backups kept
    assert path.stat().st_size <= 300
    kept = [json.loads(line)["i"] for line in second + first + current]
    assert kept == sorted(kept) and kept[-1] == 9  # newest last, in order
    assert all(len(json.loads(line)) == 2 for line in second + first + current)


def test_a_line_bigger_than_the_limit_still_goes_in_whole(tmp_path):
    path = tmp_path / "audit.jsonl"
    append_line(path, "small", max_bytes=10, backups=1)
    append_line(path, "y" * 50, max_bytes=10, backups=1)
    assert path.read_text() == "y" * 50 + "\n"
    assert (tmp_path / "audit.jsonl.1").read_text() == "small\n"


def test_no_limit_means_no_rotation(tmp_path):
    path = tmp_path / "s.jsonl"
    for _ in range(5):
        append_line(path, "z" * 100)
    assert len(path.read_text().splitlines()) == 5
    assert not (tmp_path / "s.jsonl.1").exists()


def test_audit_log_rotates_with_the_configured_limit(tmp_path, monkeypatch):
    from gotham.infrastructure.observability.audit_log import AuditLog

    monkeypatch.setenv("AGENT_AUDIT_MAX_BYTES", "400")
    log = AuditLog(tmp_path / "audit.jsonl")
    for i in range(20):
        log.emit("call", message=f"m{i}", pad="x" * 60)
    assert (tmp_path / "audit.jsonl.1").exists()
    assert (tmp_path / "audit.jsonl").stat().st_size <= 400


def test_audit_default_limit_is_fifty_megabytes(monkeypatch):
    from gotham.infrastructure.observability import audit_log

    monkeypatch.delenv("AGENT_AUDIT_MAX_BYTES", raising=False)
    assert audit_log.audit_max_bytes() == 50 * 1024 * 1024
    assert audit_log.AUDIT_BACKUPS == 5


# ── curl trace level ────────────────────────────────────────────────────────


def test_curl_trace_is_debug(monkeypatch, caplog):
    from gotham.infrastructure.documents import browser_fetch as bf

    class Result:
        returncode = 0
        stdout = b"%PDF"
        stderr = b"* Trying 1.2.3.4\n> GET /x HTTP/2\n< HTTP/2 200"

    monkeypatch.setattr(bf.subprocess, "run", lambda *a, **k: Result())

    class Pinned:
        def curl_resolve(self):
            return []

    class Policy:
        def check(self, url):
            return Pinned()

    monkeypatch.setattr(bf, "default_policy", lambda: Policy())
    caplog.set_level(logging.DEBUG, logger=bf.logger.name)
    assert bf.fetch_binary_curl("https://ir.example.com/x.pdf") == b"%PDF"
    traces = [r for r in caplog.records if "fetch trace" in r.getMessage()]
    assert traces and all(r.levelno == logging.DEBUG for r in traces)


# ── status loggers reach the run log ────────────────────────────────────────


@pytest.fixture
def root_file(tmp_path):
    root = logging.getLogger()
    handler = logging.FileHandler(tmp_path / "run.log")
    handler.setLevel(logging.INFO)
    root.addHandler(handler)
    yield tmp_path / "run.log", handler
    root.removeHandler(handler)
    handler.close()


def test_status_messages_reach_the_run_log_and_print_once(root_file, capsys):
    from gotham.infrastructure.observability.logging import get_status_logger

    path, handler = root_file
    console = logging.StreamHandler()  # a root console handler
    logging.getLogger().addHandler(console)
    try:
        get_status_logger("test.obs4").info("normalized 12 statements")
    finally:
        logging.getLogger().removeHandler(console)
    handler.flush()
    assert "normalized 12 statements" in path.read_text()
    out = capsys.readouterr()
    assert (out.out + out.err).count("normalized 12 statements") == 1


def _rotating_writer(path: str, worker: int, n: int) -> None:
    for i in range(n):
        append_line(
            path,
            json.dumps({"w": worker, "i": i, "pad": "x" * 200}),
            max_bytes=4000,
            backups=50,
        )


def test_rotation_across_processes_loses_and_splits_nothing(tmp_path):
    import multiprocessing as mp

    path = tmp_path / "audit.jsonl"
    ctx = mp.get_context("spawn")
    procs = [
        ctx.Process(target=_rotating_writer, args=(str(path), w, 60)) for w in range(4)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    files = [path, *sorted(tmp_path.glob("audit.jsonl.*"))]
    records = [json.loads(line) for f in files for line in f.read_text().splitlines()]
    assert len(records) == 240
    assert {(r["w"], r["i"]) for r in records} == {
        (w, i) for w in range(4) for i in range(60)
    }
    assert all(f.stat().st_size <= 4000 for f in files)


def test_a_writer_that_waited_through_a_rotation_writes_to_the_new_file(
    tmp_path, monkeypatch
):
    from gotham.infrastructure.observability import jsonl

    path = tmp_path / "audit.jsonl"
    path.write_text("old\n")
    real_flock = jsonl.fcntl.flock
    rotated: list[bool] = []

    def flock(fd, op):
        # another process rotates the file while this one waits for the lock
        if op == jsonl.fcntl.LOCK_EX and not rotated:
            rotated.append(True)
            path.rename(tmp_path / "audit.jsonl.1")
        return real_flock(fd, op)

    monkeypatch.setattr(jsonl.fcntl, "flock", flock)
    append_line(path, "new", max_bytes=1000, backups=2)
    assert path.read_text() == "new\n"
    assert (tmp_path / "audit.jsonl.1").read_text() == "old\n"


def test_a_bad_audit_limit_falls_back_to_the_default(monkeypatch, caplog):
    from gotham.infrastructure.observability import audit_log

    monkeypatch.setenv("AGENT_AUDIT_MAX_BYTES", "fifty")
    assert audit_log.audit_max_bytes() == audit_log.DEFAULT_AUDIT_MAX_BYTES
    assert "not a number" in caplog.text
