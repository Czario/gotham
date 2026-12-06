"""gotham.domain.errors: the typed error hierarchy (plan §1 "Errors").

Errors are classified by TYPE, never by message text (audit HAR-7, KB-16).
"""

from __future__ import annotations

import pytest

from gotham.domain import errors


@pytest.mark.parametrize(
    "cls",
    [
        errors.ConfigError,
        errors.ProviderError,
        errors.ContextOverflowError,
        errors.ToolError,
        errors.VerificationError,
        errors.DataIntegrityError,
    ],
)
def test_every_error_is_a_gotham_error(cls):
    assert issubclass(cls, errors.GothamError)
    assert issubclass(errors.GothamError, Exception)


def test_provider_error_is_retryable_by_default_and_can_say_otherwise():
    assert errors.ProviderError("rate limited").retryable is True
    assert errors.ProviderError("bad request", retryable=False).retryable is False


def test_context_overflow_is_a_provider_error_that_is_never_retryable():
    exc = errors.ContextOverflowError("prompt is 140k tokens, model allows 128k")
    assert isinstance(exc, errors.ProviderError)
    assert exc.retryable is False
    with pytest.raises(TypeError):
        errors.ContextOverflowError("x", retryable=True)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (errors.ProviderError("timeout"), True),
        (errors.ProviderError("400", retryable=False), False),
        (errors.ContextOverflowError("too long"), False),
        (errors.ConfigError("missing key"), False),
        (errors.DataIntegrityError("duplicate period"), False),
        (errors.VerificationError("no SEC cell"), False),
        (errors.ToolError("bad args"), False),
    ],
)
def test_is_retryable_reads_the_type_not_the_message(exc, expected):
    assert errors.is_retryable(exc) is expected


def test_is_retryable_is_false_for_foreign_exceptions_even_with_a_429_in_the_text():
    # KB-16: substring matching treated "429" inside an accession number as retryable.
    assert (
        errors.is_retryable(RuntimeError("accession 0000320193-24-000429 failed"))
        is False
    )


def test_message_is_kept():
    assert (
        str(errors.VerificationError("no SEC cell for Revenues"))
        == "no SEC cell for Revenues"
    )


def test_a_provider_error_subclass_can_set_retryable_on_the_class():
    class Denied(errors.ProviderError):
        retryable = False

    assert Denied("no").retryable is False
    assert Denied("no", retryable=True).retryable is True


def test_agent_provider_error_is_a_runtime_provider_error():
    exc = errors.AgentProviderError("LLM provider failed at agent call: X: y")
    assert isinstance(exc, errors.ProviderError) and isinstance(exc, RuntimeError)
    assert exc.retryable is True
    assert errors.AgentProviderError("m", retryable=False).retryable is False
    assert str(exc) == "LLM provider failed at agent call: X: y"
