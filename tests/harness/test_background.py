"""HAR-9 (D-89): background tasks inherit the job's context, stop when
cancelled and are joined with a timeout."""

from __future__ import annotations

import threading
import time

import pytest

from gotham.harness.orchestration import deadline
from gotham.harness.orchestration.background import (
    BackgroundCancelledError,
    BackgroundTask,
    BackgroundTimeoutError,
)
from gotham.harness.tracing.usage import current_run_id, run_context


def test_result_and_context_are_carried_into_the_thread():
    with run_context("run-9"), deadline.job_budget(deadline_s=60) as budget:
        task = BackgroundTask(
            lambda x: (x * 2, current_run_id(), deadline.current_budget()), 21
        )
        assert task.result(timeout=5) == (42, "run-9", budget)
    assert task.done()


def test_errors_are_re_raised_by_result():
    def boom(_):
        raise ValueError("bad")

    task = BackgroundTask(boom, None)
    with pytest.raises(ValueError, match="bad"):
        task.result(timeout=5)


def test_cancel_stops_the_work_at_its_next_budget_check():
    started, seen = threading.Event(), []

    def work(_):
        started.set()
        for _ in range(500):
            try:
                deadline.check_budget()  # what every model call and step does
            except BackgroundCancelledError as exc:
                seen.append(exc)
                raise
            time.sleep(0.01)
        return "finished"

    task = BackgroundTask(work, None)
    assert started.wait(5)
    task.cancel()
    with pytest.raises(BackgroundCancelledError):
        task.result(timeout=5)
    assert seen and task.cancelled
    assert seen[0].retryable is False


def test_cancel_outside_a_task_is_not_seen_by_the_caller():
    task = BackgroundTask(lambda _: "x", None)
    task.result(timeout=5)
    task.cancel()
    deadline.check_budget()  # the caller's thread has no stop event


def test_a_timed_out_join_cancels_the_task():
    release = threading.Event()

    def slow(_):
        while not release.wait(0.01):
            deadline.check_budget()

    task = BackgroundTask(slow, None)
    with pytest.raises(BackgroundTimeoutError, match="0.05s"):
        task.result(timeout=0.05)
    assert task.cancelled
    with pytest.raises(BackgroundCancelledError):
        task.result(timeout=5)
