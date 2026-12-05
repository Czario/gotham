"""Golden extraction snapshot for the XBRL parser and presentation builder.

Runs Arelle completely offline against a self-contained tiny 10-K fixture
(``tests/fixtures/xbrl/tiny/tiny-20230930.xml``) so S3.7 (moving the XBRL
extractors into ``src/gotham/infrastructure/xbrl/``) is protected by a real
end-to-end extraction snapshot.
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

import pytest

from gotham.infrastructure.xbrl.presentation import build_sec_presentation_snapshot
from gotham.infrastructure.xbrl.parser import FlexibleXBRLExtractor
from tests.support.golden import assert_golden_json

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "xbrl" / "tiny"
TINY_INSTANCE = FIXTURE_DIR / "tiny-20230930.xml"


def _to_jsonable(obj: Any, fixture_root: str) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return _to_jsonable(asdict(obj), fixture_root)
    if isinstance(obj, dict):
        return {
            str(k): (
                sorted(_to_jsonable(v, fixture_root))
                if k == "discovered_taxonomies" and isinstance(v, list)
                else _to_jsonable(v, fixture_root)
            )
            for k, v in obj.items()
            if k != "processing_time"
        }
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v, fixture_root) for v in obj]
    if isinstance(obj, set):
        return sorted(_to_jsonable(v, fixture_root) for v in obj)
    if isinstance(obj, str):
        return obj.replace(fixture_root, "<FIXTURE>")
    return obj


@pytest.fixture
def tiny_extraction(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Run FlexibleXBRLExtractor offline on the tiny 10-K fixture."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "arelle_cfg"))
    extractor = FlexibleXBRLExtractor(
        company_info={
            "cik": "0000000001",
            "name": "Tiny Example Corp",
            "ticker": "TINY",
            "fiscal_year_end": "0930",
        },
        filing_form_type="10-K",
        filing_date="2023-11-01",
    )
    extractor.ctrl.webCache.workOffline = True
    return extractor.extract_financial_statements(
        str(TINY_INSTANCE.resolve()),
        filing_form_type="10-K",
    )


def test_tiny_xbrl_extraction_matches_golden(tiny_extraction: dict[str, Any]) -> None:
    statements = tiny_extraction["statements"]
    assert set(statements) == {"income_statement", "balance_sheet"}

    fixture_root = str(FIXTURE_DIR.resolve())
    snapshot = _to_jsonable(tiny_extraction, fixture_root)
    assert_golden_json("xbrl/tiny_extraction.json", snapshot)


def test_tiny_xbrl_presentation_snapshot_matches_golden(
    tiny_extraction: dict[str, Any],
) -> None:
    presentation = build_sec_presentation_snapshot(
        extracted_xbrl={"arelle_data": tiny_extraction}
    )
    assert set(presentation["statements"]) == {"income", "balancesheet"}

    fixture_root = str(FIXTURE_DIR.resolve())
    snapshot = _to_jsonable(presentation, fixture_root)
    assert_golden_json("xbrl/tiny_presentation.json", snapshot)
