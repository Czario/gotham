"""Retry/escalate rules (C10 D-62; HAR-7 D-87).

* Node recovery (``recovery.with_recovery``) decides from the exception's
  TYPE (``classify_exception``), which ``hooks.with_hooks`` keeps with the
  failed state: gotham errors by their ``retryable`` flag, programming errors
  escalate, timeouts/connection errors and HTTP 429/5xx retry, anything else
  goes to the recovery judge. It used to match substrings of the message
  ("429" inside an accession number read as a rate limit, KB-16).
* The earnings worker sees only the job's error text, so it keeps
  ``JOB_NON_RETRYABLE_MARKERS``; status codes must stand alone (not digits
  inside an accession number).
"""

from __future__ import annotations

import re
from typing import Optional

from gotham.domain.errors import GothamError

_STANDALONE_402 = re.compile(r"(?<![\d-])402(?![\d-])")

#: Exception types that a retry cannot fix (programming errors).
PERMANENT_TYPES: tuple[type[BaseException], ...] = (
    TypeError,
    KeyError,
    AttributeError,
    SyntaxError,
    NameError,
    ZeroDivisionError,
    ImportError,
)

#: Exception types (or class names anywhere in the MRO, for libraries the
#: harness does not import: requests, pymongo, httpx) that are transient.
TRANSIENT_TYPES: tuple[type[BaseException], ...] = (TimeoutError, ConnectionError)
TRANSIENT_TYPE_NAMES = frozenset(
    {
        "Timeout",
        "ReadTimeout",
        "ConnectTimeout",
        "ConnectionError",
        "AutoReconnect",
        "NetworkTimeout",
        "ServerSelectionTimeoutError",
        "ExecutionTimeout",
    }
)
TRANSIENT_HTTP_STATUS = frozenset({429, 502, 503, 504})


def _status_code(exc: BaseException) -> Optional[int]:
    for holder in (exc, getattr(exc, "response", None)):
        code = getattr(holder, "status_code", None)
        if isinstance(code, int):
            return code
    return None


def _classify_one(exc: BaseException) -> Optional[dict]:
    name = type(exc).__name__
    if isinstance(exc, GothamError):
        retryable = bool(getattr(exc, "retryable", False))
        return {
            "action": "retry" if retryable else "escalate",
            "reason": f"{name} is {'retryable' if retryable else 'not retryable'}",
        }
    if isinstance(exc, PERMANENT_TYPES):
        return {"action": "escalate", "reason": f"permanent error ({name})"}
    names = {cls.__name__ for cls in type(exc).__mro__}
    if isinstance(exc, TRANSIENT_TYPES) or names & TRANSIENT_TYPE_NAMES:
        return {"action": "retry", "reason": f"transient error ({name})"}
    status = _status_code(exc)
    if status in TRANSIENT_HTTP_STATUS:
        return {"action": "retry", "reason": f"transient HTTP {status} ({name})"}
    return None


def classify_exception(exc: BaseException) -> Optional[dict]:
    """``{"action": "retry"|"escalate", "reason"}`` from the exception's type
    (or its causes'), or ``None`` when the type does not say."""
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen and len(seen) < 5:
        seen.add(id(current))
        decision = _classify_one(current)
        if decision is not None:
            return decision
        current = current.__cause__ or current.__context__
    return None


#: Job failure text that sends an earnings job straight to the dead-letter
#: queue: provider billing/auth and DB write conflicts, which re-running the
#: same filing reproduces. Everything else is re-queued.
JOB_NON_RETRYABLE_MARKERS = (
    "invalid temporary_filing_id",  # SEC-3: a bad upload id never becomes valid
    "insufficient balance",
    "payment required",
    "error code: 402",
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
    # HAR-16: no usable model (ConfigError from the agent loops)
    "agent loop unavailable",
    "cannot run the agent loops",
)


#: The provider refuses the account itself: every further call fails the same way.
_ACCOUNT_REFUSED = (
    "insufficient balance",
    "insufficient_balance",
    "insufficient_quota",
    "payment required",
    "error code: 402",
    "error code: 401",
    "invalid api key",
)


def account_is_refused(error: object) -> bool:
    """True when a provider error means no call can succeed until the user acts (D-279)."""
    low = str(error or "").lower()
    return any(marker in low for marker in _ACCOUNT_REFUSED)


def job_is_retryable(last_error: str) -> bool:
    """False when the job's error text names a failure a re-run would repeat."""
    low = str(last_error or "").lower()
    if _STANDALONE_402.search(low):  # HTTP 402, not digits of an accession number
        return False
    return not any(marker in low for marker in JOB_NON_RETRYABLE_MARKERS)


__all__ = [
    "account_is_refused",
    "JOB_NON_RETRYABLE_MARKERS",
    "PERMANENT_TYPES",
    "TRANSIENT_HTTP_STATUS",
    "TRANSIENT_TYPES",
    "TRANSIENT_TYPE_NAMES",
    "classify_exception",
    "job_is_retryable",
]
