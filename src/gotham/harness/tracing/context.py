"""Hand a run's context to the threads that do its work (CONC-2, D-104).

Progress hooks, the job budget and usage attribution are context variables.
A new thread starts with an empty context, so work a run hands to a thread
must carry the run's context with it: wrap the callable with
:func:`bind_context` in the submitting thread.
"""

from __future__ import annotations

import contextvars
from typing import Any, Callable, TypeVar

T = TypeVar("T")


def bind_context(fn: Callable[..., T]) -> Callable[..., T]:
    """Return *fn* bound to a snapshot of the current context.

    Each call runs in its own copy of that snapshot, so the bound callable
    can run in several threads at once and nothing it sets leaks back to the
    caller or between calls.
    """
    snapshot = contextvars.copy_context()

    def run(*args: Any, **kwargs: Any) -> T:
        return snapshot.copy().run(fn, *args, **kwargs)

    return run
