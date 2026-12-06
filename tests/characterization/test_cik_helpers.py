"""Characterization: the CIK helpers (C11b, DUP-18).

The audit listed five CIK normalizers. Recorded side by side (before C11)
they follow four different rules, so only the identical ones were merged
(D-63); the table keeps all of them pinned.
"""

from __future__ import annotations

from tests.support.golden import assert_golden_json

INPUTS = [
    "320193",
    "0000320193",
    " 320193 ",
    "0",
    "000",
    "",
    None,
    "CIK320193",
    "12345678901",
    "abc",
    320193,
]


def _helpers():
    from gotham.application.company_profile.agent import _pad_cik
    from gotham.application.reporting.run_report import _cik_variants as report_variants
    from gotham.infrastructure.sec.edgar import normalize_cik
    from gotham.infrastructure.storage.mongo import guidance_store

    return {
        "edgar.normalize_cik": normalize_cik,
        "company_profile._pad_cik": _pad_cik,
        "guidance_store._canonical_cik": guidance_store._canonical_cik,
        "guidance_store._cik_variants": guidance_store._cik_variants,
        "run_report._cik_variants": report_variants,
    }


def _outcome(fn, raw):
    try:
        return {"value": fn(raw)}
    except Exception as exc:  # noqa: BLE001
        return {"raises": type(exc).__name__}


def test_cik_helpers():
    table = {
        name: {repr(raw): _outcome(fn, raw) for raw in INPUTS}
        for name, fn in _helpers().items()
    }
    assert_golden_json("characterization/cik_helpers.json", table)
