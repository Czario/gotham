"""documents/mda.resolve_html_dir: where cached SEC HTML lives (C12a, D-67).

Each ``old_*`` is a verbatim copy of an expression that read the environment
itself before C12 (``xbrl_extract``, ``html_table``, ``backfill``, and two in
``mda``). The resolver with that caller's options must agree on every
combination of explicit value and environment.
"""

from __future__ import annotations

import itertools
import os
from pathlib import Path

import pytest

from gotham.infrastructure.documents.mda import resolve_html_dir

HOME = str(Path.home() / "sec_html_filings")


def old_steps(explicit):  # xbrl_extract.py, html_table.py
    return (
        explicit
        or os.getenv("SEC_HTML_DOWNLOAD_PATH")
        or (None if os.getenv("SEC_NO_DOWNLOAD_HTML", "") else HOME)
    )


def old_backfill(explicit):  # restatements/backfill.py
    return explicit or os.getenv("SEC_HTML_DOWNLOAD_PATH") or HOME


def old_mda_download(explicit):  # mda.fetch_mda_text download dir
    return (
        explicit
        or os.getenv("SEC_HTML_DOWNLOAD_PATH")
        or ("" if os.getenv("SEC_NO_DOWNLOAD_HTML", "") else HOME)
    )


def old_mda_find(explicit):  # mda.find_local_html
    raw_base = explicit or os.getenv("SEC_HTML_DOWNLOAD_PATH") or None
    if not raw_base and not os.getenv("SEC_NO_DOWNLOAD_HTML", ""):
        raw_base = HOME
    return raw_base


CASES = {
    "steps": (old_steps, {}),
    "backfill": (old_backfill, {"honor_no_download": False}),
    "mda_download": (old_mda_download, {"disabled": ""}),
    "mda_find": (old_mda_find, {}),
}
UNSET = object()


@pytest.mark.parametrize("name", sorted(CASES))
def test_resolver_matches_each_old_expression(name, monkeypatch):
    old, opts = CASES[name]
    for explicit, path, flag in itertools.product(
        [None, "", "/explicit"], [UNSET, "", "/env"], [UNSET, "", "1"]
    ):
        for var, val in (
            ("SEC_HTML_DOWNLOAD_PATH", path),
            ("SEC_NO_DOWNLOAD_HTML", flag),
        ):
            if val is UNSET:
                monkeypatch.delenv(var, raising=False)
            else:
                monkeypatch.setenv(var, val)
        assert resolve_html_dir(explicit, **opts) == old(explicit), (
            explicit,
            path,
            flag,
        )
