"""Characterization: the LLM company-identity check in earnings extraction.

It fails a document when the model says, with high confidence, that the
names are different companies; a readable answer otherwise counts as the
same company. Recorded before C9 changed the parser (D-61). Since HAR-10
(D-90) no JSON, broken JSON or a provider error raise
``CompanyIdentityUnverifiedError`` (``None`` below) instead of passing.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

REPLIES = {
    "different_high": ('{"same_company": false, "confidence": "high"}', False),
    "different_high_fenced": (
        '```json\n{"same_company": false, "confidence": " HIGH "}\n```',
        False,
    ),
    "different_high_in_prose": (
        'Answer: {"same_company": false, "confidence": "high"} done',
        False,
    ),
    "different_low": ('{"same_company": false, "confidence": "low"}', True),
    "same": ('{"same_company": true, "confidence": "high"}', True),
    "no_json": ("they look different", None),
    "broken_json": ('{"same_company": false, "confidence": }', None),
    "list": ('[{"same_company": false, "confidence": "high"}]', False),
    "message_object": (
        SimpleNamespace(content='{"same_company": false, "confidence": "high"}'),
        False,
    ),
}


@pytest.mark.parametrize("case", sorted(REPLIES))
def test_identity_check(monkeypatch, case):
    from gotham.application.earnings.agents import extraction
    from gotham.infrastructure.llm import factory

    reply, expected = REPLIES[case]
    monkeypatch.setattr(
        factory,
        "build_earnings_llm",
        lambda **kw: SimpleNamespace(invoke=lambda prompt: reply),
    )
    if expected is None:
        with pytest.raises(extraction.CompanyIdentityUnverifiedError):
            extraction._semantically_verify_same_company(
                "Apple Inc.", "Netflix", "AAPL"
            )
        return
    assert (
        extraction._semantically_verify_same_company("Apple Inc.", "Netflix", "AAPL")
        is expected
    )


def test_identity_check_fails_closed_on_a_provider_error(monkeypatch):
    from gotham.application.earnings.agents import extraction
    from gotham.infrastructure.llm import factory

    def boom(**kw):
        raise RuntimeError("provider down")

    monkeypatch.setattr(factory, "build_earnings_llm", boom)
    with pytest.raises(
        extraction.CompanyIdentityUnverifiedError, match="provider down"
    ):
        extraction._semantically_verify_same_company("A", "B")
