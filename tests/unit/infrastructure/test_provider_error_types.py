"""Provider client errors carry gotham's error types (C10, D-62).

The names and the first OpenAI bases are unchanged (see the provider error
goldens); the domain type is an extra base, so code can tell retryable
failures and context overflow apart by type.
"""

from __future__ import annotations

import httpx2 as httpx
import pytest

from gotham.domain import errors
from gotham.infrastructure.llm import clients


def _response(status: int) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("POST", "http://127.0.0.1/v1"))


@pytest.mark.parametrize(
    ("cls", "status", "retryable", "overflow"),
    [
        (clients.OpenAIContextOverflowError, 400, False, True),
        (clients.OpenAIInvalidRequestError, 400, False, False),
        (clients.OpenAIAuthenticationError, 401, False, False),
        (clients.OpenAIPermissionDeniedError, 403, False, False),
        (clients.OpenAIModelNotFoundError, 404, False, False),
        (clients.OpenAIRateLimitError, 429, True, False),
        (clients.OpenAIAPIError, 500, True, False),
    ],
)
def test_status_errors_have_domain_types(cls, status, retryable, overflow):
    exc = cls("Error code: x", response=_response(status), body=None)
    assert isinstance(exc, errors.ProviderError)
    assert errors.is_retryable(exc) is retryable
    assert isinstance(exc, errors.ContextOverflowError) is overflow
    assert str(exc) == "Error code: x"


def test_transport_and_overflow_errors_have_domain_types():
    request = httpx.Request("POST", "http://127.0.0.1/v1")
    assert errors.is_retryable(clients.OpenAITimeoutError(request=request))
    assert errors.is_retryable(clients.OpenAIConnectionError(request=request))
    overflow = clients.OpenAIAPIContextOverflowError("too long", request, body=None)
    assert isinstance(overflow, errors.ContextOverflowError)
    assert not errors.is_retryable(overflow)
