"""CONC-4 (D-106): a failed job waits longer before each new attempt.

The delay is ``--retry-delay × 2^(attempt-1)``, capped, with ±20% jitter so
workers that failed together (e.g. on a busy company lock) do not retry in
lockstep. Both workers use it.
"""

from __future__ import annotations

import pytest

from gotham.interface.workers import base
from gotham.interface.workers.base import MAX_REQUEUE_DELAY_S, requeue_delay_s
from tests.characterization.test_worker_queue_loop import _COMMON, _msg, _setup


@pytest.fixture
def mid_jitter(monkeypatch):
    monkeypatch.setattr(base, "_jitter_source", lambda: 0.5)


@pytest.mark.parametrize(("attempt", "delay"), [(1, 5), (2, 10), (3, 20), (4, 40)])
def test_delay_doubles_with_each_attempt(mid_jitter, attempt, delay):
    assert requeue_delay_s(5, attempt) == pytest.approx(delay)


def test_delay_is_capped(mid_jitter):
    assert requeue_delay_s(5, 30) == pytest.approx(MAX_REQUEUE_DELAY_S)
    assert MAX_REQUEUE_DELAY_S == 300.0


@pytest.mark.parametrize(("rand", "factor"), [(0.0, 0.8), (1.0, 1.2)])
def test_jitter_spreads_twenty_percent(monkeypatch, rand, factor):
    monkeypatch.setattr(base, "_jitter_source", lambda: rand)
    assert requeue_delay_s(10, 1) == pytest.approx(10 * factor)


@pytest.mark.parametrize("value", [0, -3])
def test_no_delay_configured_means_no_wait(value):
    assert requeue_delay_s(value, 3) == 0.0


def test_attempt_below_one_counts_as_the_first():
    assert 4.0 <= requeue_delay_s(5, 0) <= 6.0  # real jitter source


def _third_attempt_sleep(monkeypatch, w, outcome, extra):
    script = [_msg(ticker="RETRY", form_type=extra["form"], attempts=2)]
    log = _setup(monkeypatch, w, script, {"RETRY": outcome})
    monkeypatch.setattr(base, "_jitter_source", lambda: 0.5)
    args = [a if a != "2" else "5" for a in _COMMON]  # --max-attempts 5
    with pytest.raises(KeyboardInterrupt):
        w.main([*args, "--dead-letter-queue", "dlq", *extra["args"]])
    return [e[1] for e in log if e[0] == "sleep"]


def test_xbrl_worker_waits_the_backoff(monkeypatch):
    from gotham.interface.workers import xbrl_worker as w

    class App:
        _last_period_label = "FY2024"

        def cleanup(self):
            pass

    monkeypatch.setattr(w, "_build_app", lambda: App())
    sleeps = _third_attempt_sleep(monkeypatch, w, False, {"form": "10-K", "args": []})
    assert sleeps == [pytest.approx(28)]  # 7 s x 2^(3-1)


def test_earnings_worker_waits_the_backoff(monkeypatch):
    from gotham.interface.workers import earnings_worker as w

    monkeypatch.setattr(w, "build_graph", lambda: "graph")
    monkeypatch.setattr(w, "_cleanup_temporary_filing", lambda p: None)
    sleeps = _third_attempt_sleep(
        monkeypatch, w, "timeout", {"form": "8-K", "args": ["-s", "income"]}
    )
    assert sleeps == [pytest.approx(28)]
