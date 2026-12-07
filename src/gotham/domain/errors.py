"""Typed errors for the whole system.

Code decides what to do with a failure from its TYPE (retry, escalate, stop),
never from its message text (audit HAR-7, KB-16). Every error raised by gotham
code on purpose is a ``GothamError``.

Since C10 the provider clients and the agent loops raise these types (D-62).
The retry/escalate decisions still read message text
(``harness/orchestration/failure_rules.py``, KB-16/KB-18) until Stage 5
switches them to ``is_retryable``.
"""

from __future__ import annotations

from typing import NoReturn


class GothamError(Exception):
    """Base class of every deliberate gotham error."""


class ConfigError(GothamError):
    """Missing or invalid configuration. Never retryable."""


class ProviderError(GothamError):
    """A model provider call failed.

    ``retryable`` says whether the same call may succeed later (timeouts, rate
    limits, 5xx) or never will (bad request, unsupported feature). A subclass
    may set it on the class; passing it to the constructor overrides that.
    """

    retryable: bool = True

    def __init__(self, message: str, *, retryable: bool | None = None) -> None:
        super().__init__(message)
        if retryable is not None:
            self.retryable = retryable


class ContextOverflowError(ProviderError):
    """The request does not fit the model's context window. Never retryable."""

    retryable = False

    def __init__(self, message: str) -> None:
        super().__init__(message)


class AgentProviderError(ProviderError, RuntimeError):
    """An agent loop's model call failed; callers see the provider's message.

    Raised by both agent loops ``from`` the provider error; ``retryable``
    comes from that error's type.
    """


class AgentContextOverflowError(AgentProviderError, ContextOverflowError):
    """An agent loop's request did not fit the model's context window.

    Never retryable: re-running the same input overflows again (HAR-3, D-76).
    Its text always contains "context window exceeded" so the earnings worker,
    which sees only the error text, dead-letters the job (KB-18).
    """

    retryable = False

    def __init__(self, message: str) -> None:
        AgentProviderError.__init__(self, message, retryable=False)


class ToolError(GothamError):
    """A tool was called with invalid arguments or failed. Reported to the model."""


class VerificationError(GothamError):
    """A value failed the SEC verification gate and must not be written."""


class DataIntegrityError(GothamError):
    """Stored data is inconsistent with what a write expects."""


class LockUnavailableError(GothamError):
    """Another job holds this company's write lock; retry the job later.

    Its text always says "company lock busy" so workers, which see only the
    error text, retry the job (CONC-1a, D-102).
    """

    retryable = True

    def __init__(self, key: str) -> None:
        super().__init__(f"company lock busy: {key} is held by another job")
        self.key = key


def is_retryable(exc: BaseException) -> bool:
    """True only for a ``ProviderError`` that says it is retryable."""
    return isinstance(exc, ProviderError) and exc.retryable


class StoredHierarchyChangedError(DataIntegrityError):
    """The stored hierarchy changed after the hierarchy step planned against it.

    Persist checks this under the company lock and writes nothing; the job is
    retried and plans again from the new rows. Its text always says "stored
    hierarchy changed" (CONC-1b, D-103).
    """

    retryable = True

    def __init__(self, statements: list[str]) -> None:
        names = ", ".join(sorted(statements))
        super().__init__(
            f"stored hierarchy changed since it was read: {names}; "
            "retry to plan against the current rows"
        )
        self.statements = sorted(statements)


class SignVerificationError(ValueError):
    """The source cell cannot establish the value's displayed sign.

    Raised by the SEC HTML verification gate (and by
    :func:`reject_unverified_value`); a ``ValueError`` as it has always been.
    """


def reject_unverified_value(description: str) -> NoReturn:
    """Refuse a value that has no verified SEC HTML cell."""
    raise SignVerificationError(f"{description} has no verified SEC HTML cell")
