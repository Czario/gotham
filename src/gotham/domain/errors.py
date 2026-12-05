"""Typed errors for the whole system.

Code decides what to do with a failure from its TYPE (retry, escalate, stop),
never from its message text (audit HAR-7, KB-16). Every error raised by gotham
code on purpose is a ``GothamError``.

Stage 3 only adds the hierarchy; legacy code still raises its own exceptions.
Stage 4 (C10) maps today's retry/escalate outcomes onto these types.
"""

from __future__ import annotations


class GothamError(Exception):
    """Base class of every deliberate gotham error."""


class ConfigError(GothamError):
    """Missing or invalid configuration. Never retryable."""


class ProviderError(GothamError):
    """A model provider call failed.

    ``retryable`` says whether the same call may succeed later (timeouts, rate
    limits, 5xx) or never will (bad request, unsupported feature).
    """

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class ContextOverflowError(ProviderError):
    """The request does not fit the model's context window. Never retryable."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class ToolError(GothamError):
    """A tool was called with invalid arguments or failed. Reported to the model."""


class VerificationError(GothamError):
    """A value failed the SEC verification gate and must not be written."""


class DataIntegrityError(GothamError):
    """Stored data is inconsistent with what a write expects."""


def is_retryable(exc: BaseException) -> bool:
    """True only for a ``ProviderError`` that says it is retryable."""
    return isinstance(exc, ProviderError) and exc.retryable
