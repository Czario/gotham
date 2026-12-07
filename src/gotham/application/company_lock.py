"""One company's write phases never overlap (CONC-1a, D-102).

Filings persist, the earnings save and earnings Q4 derivation all rewrite
the same company data (concept rows, values, stale sweeps). They run under
one lock per company, ``company:<10-digit CIK>``, shared by both pipelines.

The lock comes from the composition root: workers install the Redis lease
(``infrastructure/storage/redis/locks.py``) so separate processes exclude
each other; the default is an in-process lock, which covers threads of one
process (CLI batch runs) only.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from gotham.application.ports import CompanyLock
from gotham.domain.errors import LockUnavailableError
from gotham.domain.forms import pad_cik
from gotham.harness.tracing.hooks import report_call

#: How long a step waits for a busy company before failing retryably.
DEFAULT_WAIT_S = 120.0


def company_key(cik: Any) -> str:
    return f"company:{pad_cik(cik)}"


class LocalCompanyLock:
    """Per-key locks for the threads of one process (not reentrant)."""

    def __init__(self, wait_s: float = DEFAULT_WAIT_S) -> None:
        self.wait_s = wait_s
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @contextmanager
    def hold(self, key: str) -> Iterator[None]:
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        if not lock.acquire(timeout=self.wait_s):
            raise LockUnavailableError(key)
        try:
            yield
        finally:
            lock.release()


_LOCK: CompanyLock = LocalCompanyLock()


def configure_company_lock(lock: CompanyLock) -> None:
    """Install the lock every write step uses (called by the composition root)."""
    global _LOCK
    _LOCK = lock


def get_company_lock() -> CompanyLock:
    return _LOCK


def run_locked(state: dict, step: Callable[[dict], dict], *, label: str) -> dict:
    """Run *step* under the company lock of ``state["cik"]``.

    No CIK means nothing company-scoped is written, so the step runs as is. A
    busy lock fails the step with the retryable "company lock busy" error and
    the step does not run.
    """
    cik = state.get("cik")
    if not cik:
        return step(state)
    try:
        with _LOCK.hold(company_key(cik)):
            return step(state)
    except LockUnavailableError as exc:
        report_call(f"  [{label}]  ✗ {exc}")
        return {**state, "status": "failed", "error": str(exc)}
