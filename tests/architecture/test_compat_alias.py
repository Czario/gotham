"""Architecture guard: Stage 3 alias stubs and ``gotham._compat`` are gone (S3.17)."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKIP_ROOTS = {".venv", ".git", "build", "dist", "node_modules"}


def test_compat_module_is_removed() -> None:
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("gotham._compat")


def test_no_alias_module_stubs_remain() -> None:
    leftovers: list[str] = []
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT)
        if rel.parts[0] in SKIP_ROOTS or rel.parts[0] in ("tests", "tools"):
            continue
        if "alias_module(" in path.read_text(encoding="utf-8", errors="ignore"):
            leftovers.append(rel.as_posix())
    assert not leftovers, f"Alias stubs must be removed after S3.17: {leftovers}"


def test_data_normalization_service_lazy_export() -> None:
    import data_normalization_service
    from gotham.application.normalization.service import FinancialNormalizationService

    assert (
        data_normalization_service.FinancialNormalizationService
        is FinancialNormalizationService
    )
    with pytest.raises(AttributeError):
        _ = data_normalization_service.__getattr__("does_not_exist")
