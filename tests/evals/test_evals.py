"""Golden-task evals.  ``make eval`` (replay) / ``make eval-live`` (real model)."""

from __future__ import annotations

import pytest

from tests.evals.runner import live_mode, load_tasks, run_task

TASKS = load_tasks()

pytestmark = pytest.mark.eval
if live_mode():
    pytestmark = [pytest.mark.eval, pytest.mark.live, pytest.mark.requires_network]


@pytest.mark.parametrize("task", TASKS, ids=[t["id"] for t in TASKS])
def test_golden_task(task, eval_results):
    if live_mode() and task.get("replay_only"):
        pytest.skip("transcript-specific task (replay only)")
    result = run_task(task)
    eval_results.append(result)
    assert result.passed, (
        f"{task['id']}: score={result.score} error={result.error} fields={result.fields}"
    )
