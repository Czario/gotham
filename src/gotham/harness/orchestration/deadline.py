"""Per-job wall-clock deadline and token/cost budget (HAR-6, D-86).

A worker opens ``job_budget(...)`` around one job. Every model call is
charged (``charge``, from the engine's usage record) and ``check_budget`` runs
before every model call and every workflow step; past the deadline or over a
cap it raises ``JobBudgetExceededError``, which is never retried. Without an
open budget (CLIs, tests) nothing is checked.
"""

from __future__ import annotations

import contextlib
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

from gotham.domain.errors import GothamError


class JobBudgetExceededError(GothamError):
    """The job passed its deadline or its token/cost budget. Never retryable;
    its text always contains "job deadline exceeded" or "job budget exceeded"
    so the worker, which sees only text, dead-letters it."""

    retryable = False


@dataclass
class JobBudget:
    deadline: Optional[float] = None  # time.monotonic() value
    max_tokens: Optional[int] = None
    max_cost_usd: Optional[float] = None
    price: Optional[Callable[[Any], Optional[float]]] = None
    started: float = field(default_factory=lambda: time.monotonic())
    tokens: int = 0
    cost_usd: float = 0.0

    def remaining_s(self) -> Optional[float]:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - time.monotonic())


_BUDGET: ContextVar[Optional[JobBudget]] = ContextVar("gotham_job_budget", default=None)


def current_budget() -> Optional[JobBudget]:
    return _BUDGET.get()


@contextlib.contextmanager
def job_budget(
    *,
    deadline_s: Optional[float] = None,
    max_tokens: Optional[int] = None,
    max_cost_usd: Optional[float] = None,
    price: Optional[Callable[[Any], Optional[float]]] = None,
) -> Iterator[JobBudget]:
    """Open a budget for one job; a zero or ``None`` limit is off."""
    now = time.monotonic()
    budget = JobBudget(
        deadline=now + deadline_s if deadline_s else None,
        max_tokens=max_tokens or None,
        max_cost_usd=max_cost_usd or None,
        price=price,
        started=now,
    )
    token = _BUDGET.set(budget)
    try:
        yield budget
    finally:
        _BUDGET.reset(token)


def charge(record: Any) -> None:
    """Add one model call's tokens (and cost, when priced) to the budget."""
    budget = _BUDGET.get()
    if budget is None:
        return
    budget.tokens += int(getattr(record, "input_tokens", 0) or 0) + int(
        getattr(record, "output_tokens", 0) or 0
    )
    cost = getattr(record, "cost_usd", None)
    if cost is None and budget.price is not None:
        cost = budget.price(record)
    budget.cost_usd += float(cost or 0.0)


def check_budget() -> None:
    """Raise ``JobBudgetExceededError`` when the open budget is spent (and
    ``BackgroundCancelledError`` inside a cancelled background task)."""
    from gotham.harness.orchestration.background import check_cancelled

    check_cancelled()  # HAR-9: a cancelled background task stops here
    budget = _BUDGET.get()
    if budget is None:
        return
    if budget.deadline is not None and time.monotonic() >= budget.deadline:
        raise JobBudgetExceededError(
            f"job deadline exceeded after {budget.deadline - budget.started:.0f}s"
        )
    if budget.max_tokens is not None and budget.tokens > budget.max_tokens:
        raise JobBudgetExceededError(
            f"job budget exceeded: {budget.tokens} tokens > {budget.max_tokens}"
        )
    if budget.max_cost_usd is not None and budget.cost_usd > budget.max_cost_usd:
        raise JobBudgetExceededError(
            f"job budget exceeded: ${budget.cost_usd:.2f} > ${budget.max_cost_usd:.2f}"
        )


__all__ = [
    "JobBudget",
    "JobBudgetExceededError",
    "charge",
    "check_budget",
    "current_budget",
    "job_budget",
]
