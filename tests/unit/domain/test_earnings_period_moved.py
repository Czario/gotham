"""The period contract moved to gotham.domain.earnings.period (S3.3).

The old module re-exports every name as the SAME object, so isinstance checks,
`except PeriodDetectionError` and pickled references keep working.
"""

from __future__ import annotations

import pytest

import gotham.application.earnings.agents.period as old
import gotham.domain.earnings.period as new

MOVED = [
    "PeriodDetectionError",
    "DetectedPeriod",
    "_MONTH_NAME_RE",
    "parse_period_end_date",
    "require_detected_period",
    "format_period_label",
    "parse_iso_period_end",
    "parse_detected_period_end",
]


@pytest.mark.parametrize("name", MOVED)
def test_old_name_is_the_same_object(name):
    assert getattr(old, name) is getattr(new, name)


def test_domain_period_does_not_import_the_agent():
    import ast
    from pathlib import Path

    tree = ast.parse(Path(new.__file__).read_text())
    modules = {
        n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
    } | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not {m for m in modules if m.startswith("earnings_agents")}
