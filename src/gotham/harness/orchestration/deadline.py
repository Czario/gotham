"""Per-job wall-clock deadline and token/cost budget (HAR-6, D-86).

A worker opens ``job_budget(...)`` around one job. Every model call is
charged (``charge``, from the engine's usage record) and ``check_budget`` runs
before every model call and every workflow step; past the deadline or over a
cap it raises ``JobBudgetExceededError``, which is never retried. Without an
open budget (CLIs, tests) nothing is checked.

A job made of many filings calls ``restart_deadline`` before each one, so the
time limit is per filing (D-248). The token and cost caps span the whole job.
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
    deadline_s: Optional[float] = None
    on_deadline: Optional[Callable[[float], None]] = None  # told every new deadline

    def restart_deadline(self) -> None:
        """Give the next piece of work the whole time limit again."""
        if not self.deadline_s:
            return
        self.started = time.monotonic()
        self.deadline = self.started + self.deadline_s
        if self.on_deadline is not None:
            self.on_deadline(self.deadline)

    def out_of_time(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def over_cap(self) -> Optional[str]:
        """Which token or cost cap is passed ("240 tokens > 200"), else ``None``."""
        if self.max_tokens is not None and self.tokens > self.max_tokens:
            return f"{self.tokens} tokens > {self.max_tokens}"
        if self.max_cost_usd is not None and self.cost_usd > self.max_cost_usd:
            return f"${self.cost_usd:.2f} > ${self.max_cost_usd:.2f}"
        return None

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
    on_deadline: Optional[Callable[[float], None]] = None,
) -> Iterator[JobBudget]:
    """Open a budget for one job; a zero or ``None`` limit is off. *on_deadline*
    gets the deadline (``time.monotonic()``) now and at every restart."""
    now = time.monotonic()
    budget = JobBudget(
        deadline=now + deadline_s if deadline_s else None,
        max_tokens=max_tokens or None,
        max_cost_usd=max_cost_usd or None,
        price=price,
        started=now,
        deadline_s=deadline_s or None,
        on_deadline=on_deadline,
    )
    if on_deadline is not None and budget.deadline is not None:
        on_deadline(budget.deadline)
    token = _BUDGET.set(budget)
    try:
        yield budget
    finally:
        _BUDGET.reset(token)


def restart_deadline() -> None:
    """Restart the open budget's clock before the next filing (D-248)."""
    budget = _BUDGET.get()
    if budget is not None:
        budget.restart_deadline()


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
    if budget.deadline is not None and budget.out_of_time():
        raise JobBudgetExceededError(
            f"job deadline exceeded after {budget.deadline - budget.started:.0f}s"
        )
    over = budget.over_cap()
    if over:
        raise JobBudgetExceededError(f"job budget exceeded: {over}")


__all__ = [
    "JobBudget",
    "JobBudgetExceededError",
    "charge",
    "check_budget",
    "current_budget",
    "job_budget",
    "restart_deadline",
]
