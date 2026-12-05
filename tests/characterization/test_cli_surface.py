"""Characterization: every console script's command-line surface.

``--help`` output is the user-facing contract of each command (flags, aliases,
defaults, typos such as ``--guidence-only``).  Each script runs in a fresh
subprocess with ``.env`` loading disabled and a fixed terminal width, and the
output is pinned to a golden file.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.golden import assert_golden

ROOT = Path(__file__).resolve().parents[2]

# [project.scripts] in pyproject.toml → "module:function"
SCRIPTS = {
    "main": "gotham.interface.cli.sec_scraper:main",
    "load-statement": "gotham.interface.cli.sec_scraper:load_statement_cli",
    "sec-scraper-worker": "gotham.interface.workers.xbrl_worker:main",
    "filings-agent": "gotham.interface.cli.filings_cli:main",
    "earnings": "gotham.interface.cli.earnings:main",
    "earnings-backfill": "gotham.interface.cli.earnings_backfill:main",
    "earnings-8k-worker": "gotham.interface.workers.earnings_worker:main",
    "earnings-failures": "gotham.interface.cli.earnings_failures:main",
}

_RUNNER = """
import sys, dotenv, dotenv.main
dotenv.load_dotenv = dotenv.main.load_dotenv = lambda *a, **k: False
sys.argv = [{name!r}, "--help"]
mod, fn = {target!r}.split(":")
import importlib
try:
    rc = getattr(importlib.import_module(mod), fn)()
except SystemExit as e:
    rc = e.code
print("[exit]", rc)
"""


def run_help(name: str, target: str, tmp_path: Path) -> str:
    env = {
        **os.environ,
        "COLUMNS": "100",
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-c", _RUNNER.format(name=name, target=target)],
        cwd=tmp_path,  # importing sec_scraper_cli creates ./logs in the cwd (ENV-6)
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return proc.stdout + ("\n[stderr]\n" + proc.stderr if proc.returncode else "")


@pytest.mark.slow
@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_console_script_help(name, tmp_path):
    out = run_help(name, SCRIPTS[name], tmp_path)
    assert "[exit]" in out, out[-2000:]
    assert_golden(f"cli/{name}.help.txt", out)


def test_pyproject_scripts_are_all_covered():
    import tomllib

    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    # earnings-run-once is an alias of earnings (same target).
    assert {k for k in scripts if k != "earnings-run-once"} == set(SCRIPTS)
    assert scripts["earnings-run-once"] == scripts["earnings"]
    for k, v in SCRIPTS.items():
        assert scripts[k] == v
