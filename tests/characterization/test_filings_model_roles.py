"""Pin which model name each filings role gets (config/filings.get_model_name).

HIERARCHY_MODEL serves the hierarchy, review and html_extract roles;
GUIDANCE_MODEL serves guidance; everything else uses MODEL_NAME.
"""

from __future__ import annotations

import pytest

from gotham.infrastructure.config import filings


@pytest.fixture
def models(monkeypatch):
    monkeypatch.setattr(filings, "MODEL_NAME", "base-model")
    monkeypatch.setattr(filings, "HIERARCHY_MODEL", "tree-model")
    monkeypatch.setattr(filings, "GUIDANCE_MODEL", "guide-model")


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("hierarchy", "tree-model"),
        ("review", "tree-model"),
        ("html_extract", "tree-model"),
        ("guidance", "guide-model"),
        ("decide", "base-model"),
        (None, "base-model"),
    ],
)
def test_role_models(models, role, expected):
    assert filings.get_model_name("deepseek", role) == expected


def test_role_models_fall_back_to_model_name_when_unset(monkeypatch):
    monkeypatch.setattr(filings, "MODEL_NAME", "base-model")
    monkeypatch.setattr(filings, "HIERARCHY_MODEL", "")
    monkeypatch.setattr(filings, "GUIDANCE_MODEL", "")
    assert filings.get_model_name("groq", "hierarchy") == "base-model"
    assert filings.get_model_name("groq", "guidance") == "base-model"
