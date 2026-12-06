"""Characterization: the LLM company-identity check in earnings extraction.

It fails a document only when the model says, with high confidence, that the
names are different companies; anything else (low confidence, no JSON,
broken JSON, a provider error) counts as the same company. Recorded before
C9 changed the parser (D-61).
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
    "no_json": ("they look different", True),
    "broken_json": ('{"same_company": false, "confidence": }', True),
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
    assert (
        extraction._semantically_verify_same_company("Apple Inc.", "Netflix", "AAPL")
        is expected
    )


def test_identity_check_survives_a_provider_error(monkeypatch):
    from gotham.application.earnings.agents import extraction
    from gotham.infrastructure.llm import factory

    def boom(**kw):
        raise RuntimeError("provider down")

    monkeypatch.setattr(factory, "build_earnings_llm", boom)
    assert extraction._semantically_verify_same_company("A", "B") is True
