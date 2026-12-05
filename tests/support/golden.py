"""Golden-file snapshots.

``assert_golden(name, text)`` compares *text* with ``tests/golden/<name>``.
Run ``uv run pytest --update-golden`` (or ``make golden``) to (re)write the
files after an intended change, then review the diff in git.
"""

from __future__ import annotations

import difflib
import json
from pathlib import Path
from typing import Any

GOLDEN_DIR = Path(__file__).resolve().parent.parent / "golden"

# Set by the ``--update-golden`` option in tests/conftest.py.
UPDATE = False


def _normalize(text: str) -> str:
    return (
        "\n".join(
            line.rstrip() for line in text.replace("\r\n", "\n").split("\n")
        ).rstrip()
        + "\n"
    )


def assert_golden(name: str, text: str) -> None:
    path = GOLDEN_DIR / name
    actual = _normalize(text)
    if UPDATE or not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(actual)
        if not UPDATE:
            raise AssertionError(
                f"golden file {path.relative_to(GOLDEN_DIR.parent.parent)} did not exist; "
                "it was written now — review it and re-run"
            )
        return
    expected = path.read_text()
    if actual != expected:
        diff = "".join(
            difflib.unified_diff(
                expected.splitlines(keepends=True),
                actual.splitlines(keepends=True),
                fromfile=f"golden/{name}",
                tofile="actual",
                n=2,
            )
        )
        raise AssertionError(
            f"output differs from golden/{name} (run with --update-golden if intended):\n"
            + diff[:6000]
        )


def assert_golden_json(name: str, data: Any) -> None:
    assert_golden(name, json.dumps(data, indent=2, sort_keys=True, default=str))
