"""Shared setup for the infrastructure tests."""

from __future__ import annotations

import pytest

from gotham.infrastructure.config import earnings as earnings_cfg
from gotham.infrastructure.config import filings as filings_cfg


@pytest.fixture(autouse=True)
def ollama_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ollama has no built-in address (D-227); tests that build it need one."""
    for cfg in (earnings_cfg, filings_cfg):
        monkeypatch.setattr(cfg, "OLLAMA_BASE_URL", "http://127.0.0.1:9")
