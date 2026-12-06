"""Retry/escalate rules that read failure TEXT (C10, D-62).

The two places that decide on a failure from its message share this module:
the node recovery wrapper (``recovery.with_recovery``) and the earnings job
worker. Both receive only a string: ``hooks.with_hooks`` turns a node's
exception into ``"<node> raised: <message>"`` and the worker reads the final
state's ``error``. Text matching has known faults that are kept on purpose
until Stage 5 switches these decisions to ``domain.errors.is_retryable``:

* KB-16: substring matching. ``"429"`` inside an accession number reads as a
  rate limit, and the ``"typeerror:"`` patterns never see a type name because
  hooks drops it.
* KB-18: a context-overflow message is not in ``JOB_NON_RETRYABLE_MARKERS``,
  so the worker re-queues a job that can never succeed.
"""

from __future__ import annotations

from typing import Optional

#: Node failure text that means "retry" (checked after the permanent ones).
NODE_TRANSIENT_PATTERNS = (
    "timeout",
    "timed out",
    "connectionerror",
    "connection reset",
    "connection refused",
    "rate limit",
    "ratelimit",
    "429",
    "502",
    "503",
    "504",
    "temporarily unavailable",
    "autoreconnect",
    "networktimeout",
    "serverselectiontimeouterror",
)

#: Node failure text that means "escalate" (programming errors).
NODE_PERMANENT_PATTERNS = (
    "typeerror:",
    "keyerror:",
    "attributeerror:",
    "syntaxerror:",
    "nameerror:",
    "zerodivisionerror:",
    "importerror:",
    "modulenotfounderror:",
)

#: Job failure text that sends an earnings job straight to the dead-letter
#: queue: provider billing/auth and DB write conflicts, which re-running the
#: same filing reproduces. Everything else is re-queued.
JOB_NON_RETRYABLE_MARKERS = (
    "invalid temporary_filing_id",  # SEC-3: a bad upload id never becomes valid
    "402",
    "insufficient balance",
    "payment required",
    "invalid api key",
    "authentication",
    "unauthorized",
    "duplicate key",
    "e11000",
    # HAR-3 / KB-18: the same input overflows the context window again.
    "context window exceeded",  # AgentContextOverflowError text
    "maximum context length",
    "context_length_exceeded",
    # HAR-6: a job out of time or budget would be again (JobBudgetExceededError)
    "job deadline exceeded",
    "job budget exceeded",
)


def classify_node_error(error: str) -> Optional[dict]:
    """``{"action": "retry"|"escalate", "reason": ...}``, or ``None`` if unknown."""
    low = (error or "").lower()
    for pat in NODE_PERMANENT_PATTERNS:
        if pat in low:
            return {
                "action": "escalate",
                "reason": f"deterministic classification: permanent error ({pat.rstrip(':')})",
            }
    for pat in NODE_TRANSIENT_PATTERNS:
        if pat in low:
            return {
                "action": "retry",
                "reason": f"deterministic classification: transient error ({pat})",
            }
    return None


def job_is_retryable(last_error: str) -> bool:
    """False when the job's error text names a failure a re-run would repeat."""
    low = str(last_error or "").lower()
    return not any(marker in low for marker in JOB_NON_RETRYABLE_MARKERS)


__all__ = [
    "JOB_NON_RETRYABLE_MARKERS",
    "NODE_PERMANENT_PATTERNS",
    "NODE_TRANSIENT_PATTERNS",
    "classify_node_error",
    "job_is_retryable",
]
