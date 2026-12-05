"""Evals are excluded from ``make test`` (marker ``eval``); run ``make eval``."""

import pytest

from tests.evals.runner import EvalResult, write_report

_RESULTS: list[EvalResult] = []


@pytest.fixture
def eval_results():
    return _RESULTS


def pytest_sessionfinish(session, exitstatus):
    if _RESULTS:
        path = write_report(_RESULTS)
        print(f"\neval report: {path}")
