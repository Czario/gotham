"""A stand-in SEC HTML verifier that verifies every value as given.

For tests of persistence plumbing (KB-2): they exercise what happens after the
gate, so they pass this as ``persist_statement_bundle(verifier=...)`` instead of
SEC HTML. The gate itself is tested in ``tests/unit/agent/test_sec_html_sign.py``
and ``test_sh1_html_recovered_gate.py``.
"""

from __future__ import annotations

from itertools import count
from typing import Any

from gotham.infrastructure.verification.sec_html_gate import VerifiedSign


class VerifyEverything:
    def __init__(self) -> None:
        self._ids = count(1)

    def _sign(self, value: Any, concept: str = "") -> VerifiedSign:
        n = next(self._ids)
        return VerifiedSign(float(value), f"fake-{n}", f"ctx-{n}", concept, str(value))

    def verify(self, *, value: Any, concept: str = "", **_: Any) -> VerifiedSign:
        return self._sign(value, concept)

    def verify_rendered_table_cell(
        self, *, value: Any, concept: str = "", **_: Any
    ) -> VerifiedSign:
        return self._sign(value, concept)

    def verify_unique(self, *, value: Any, concept: str = "", **_: Any) -> VerifiedSign:
        return self._sign(value, concept)
