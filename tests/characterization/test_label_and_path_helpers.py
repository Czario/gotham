"""Characterization: label-match keys and polluted-path checks (C11f, DUP-18).

Recorded on the copies before they shared ``domain/concepts`` (D-66): the
earnings and guidance label keys, and both polluted-path checks, including
how each treats ``None`` and non-string input.
"""

from __future__ import annotations

import pytest

from tests.support.golden import assert_golden_json

LABELS = [
    "  Net  Sales ",
    "A\tB\nC",
    " x y",
    "İstanbul",
    "",
    "Net sales\n\nus-gaap:X",
    None,
]
PATHS = [
    "404",
    "555",
    "001.404.002",
    "404.001",
    "001.555.002",
    "",
    "001.002.003",
    "1404.2",
    "4040",
    None,
    404,
    "a.555",
]


def _outcome(fn, raw):
    try:
        return {"value": fn(raw)}
    except Exception as exc:  # noqa: BLE001
        return {"raises": type(exc).__name__}


def test_label_and_path_helpers():
    from gotham.application.earnings.derive import _norm_label as earnings_key
    from gotham.infrastructure.storage.mongo import earnings_values, guidance_store
    from gotham.infrastructure.storage.mongo import normalization_repos as repos

    table = {
        "earnings_label_key": {repr(s): _outcome(earnings_key, s) for s in LABELS},
        "guidance_label_key": {
            repr(s): _outcome(guidance_store._norm_label, s) for s in LABELS
        },
        "repos_is_polluted": {
            repr(p): _outcome(repos.is_polluted_path, p) for p in PATHS
        },
        "earnings_is_polluted": {
            repr(p): _outcome(earnings_values._is_polluted_path, p) for p in PATHS
        },
        "regex_matches": {
            repr(p): bool(repos._POLLUTED_PATH_RX.search(p))
            for p in PATHS
            if isinstance(p, str)
        },
    }
    assert_golden_json("characterization/label_and_path_helpers.json", table)


@pytest.mark.parametrize("mod", ["normalization_repos", "earnings_values"])
def test_regexes_are_equal(mod):
    import importlib

    m = importlib.import_module(f"gotham.infrastructure.storage.mongo.{mod}")
    assert m._POLLUTED_PATH_RX.pattern == r"(^|\.)(404|555)(\.|$)"
    assert tuple(m._POLLUTED_PATH_SEGMENTS) == ("404", "555")
