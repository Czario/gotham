"""``main`` hands its outcome to the run recorder (admin's Gotham log view)."""

from __future__ import annotations

import argparse
from typing import Any

import pytest

from gotham.interface.cli import sec_scraper


class Recorder:
    def __init__(self) -> None:
        self.finished: tuple[str, int] | None = None
        self.text: list[str] = []

    def add_text(self, t: str) -> None:
        self.text.append(t)

    def finish(self, status: str, code: int) -> None:
        self.finished = (status, code)


class RunLog:
    closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def wired(monkeypatch):
    rec, log = Recorder(), RunLog()
    args = argparse.Namespace(verbose=False, debug=False)
    parser = type("P", (), {"parse_args": lambda self, argv: args})()
    for name, value in {
        "build_main_parser": lambda: parser,
        "check_input_options": lambda a: None,
        "require_form_spec": lambda a: {"earnings_forms": [], "xbrl_forms": ["10-K"]},
        "configure_logging": lambda a: None,
        "open_run_log": lambda a: log,
        "start_progress": lambda a, v: object(),
        "check_period_options": lambda a: (None, None),
        "resolve_html_download_path": lambda a, p, v: "",
        "start_run_recording": lambda a, argv, rl, p: rec,
    }.items():
        monkeypatch.setattr(sec_scraper, name, value)
    monkeypatch.setattr("gotham.interface.composition.install_runtime", lambda: None)
    return rec, log, monkeypatch


def run_with(monkeypatch: Any, action: Any) -> None:
    monkeypatch.setattr(sec_scraper, "_run_filings", action)
    sec_scraper.main(["--companies", "META"])


def test_success_is_recorded_completed(wired):
    rec, log, mp = wired
    run_with(mp, lambda *a, **k: None)
    assert rec.finished == ("completed", 0) and log.closed


def test_error_is_recorded_failed(wired):
    rec, log, mp = wired

    def boom(*a: Any, **k: Any) -> None:
        raise RuntimeError("boom")

    with pytest.raises(SystemExit):
        run_with(mp, boom)
    assert rec.finished == ("failed", 1)
    assert "Error: boom" in rec.text


def test_ctrl_c_is_recorded_interrupted(wired):
    rec, _, mp = wired

    def stop(*a: Any, **k: Any) -> None:
        raise KeyboardInterrupt

    with pytest.raises(SystemExit):
        run_with(mp, stop)
    assert rec.finished == ("interrupted", 1)


def test_exit_one_is_failed_and_exit_zero_is_not(wired):
    rec, _, mp = wired

    def exit_with(code: int):
        def f(*a: Any, **k: Any) -> None:
            raise SystemExit(code)

        return f

    with pytest.raises(SystemExit):
        run_with(mp, exit_with(1))
    assert rec.finished == ("failed", 1)
    with pytest.raises(SystemExit):
        run_with(mp, exit_with(0))
    assert rec.finished == ("completed", 0)


def test_run_without_recorder_still_works(wired):
    _, log, mp = wired
    mp.setattr(sec_scraper, "start_run_recording", lambda *a: None)
    run_with(mp, lambda *a, **k: None)
    assert log.closed
