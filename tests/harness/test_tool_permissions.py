"""harness/tools/permissions.py: declared tool permissions (C6).

Declared only: nothing is blocked yet (current behavior). Stage 5 SEC-6
enforces them in a before-tool callback.
"""

from __future__ import annotations

import pytest
from gotham.harness.tools.schema import tool

from gotham.harness.tools.permissions import (
    ToolPermission,
    denied_message,
    mark,
    permission_of,
)


def _make():
    @tool
    def probe(x: int) -> str:
        """Probe."""
        return str(x)

    return probe


def test_tools_are_read_unless_marked():
    t = _make()
    assert permission_of(t) is ToolPermission.READ
    assert mark(t, ToolPermission.WRITE) is t
    assert permission_of(t) is ToolPermission.WRITE
    assert t.invoke({"x": 2}) == "2"  # marking changes nothing else


def test_marking_keeps_other_metadata():
    t = _make()
    t.metadata = {"owner": "x"}
    mark(t, ToolPermission.DESTRUCTIVE)
    assert t.metadata == {"owner": "x", "permission": "destructive"}


@pytest.mark.parametrize(
    ("permission", "granted", "message"),
    [
        (ToolPermission.READ, set(), None),
        (ToolPermission.WRITE, {ToolPermission.WRITE}, None),
        (
            ToolPermission.WRITE,
            set(),
            "Tool error: probe needs 'write' permission, not granted for this run.",
        ),
    ],
)
def test_denied_message(permission, granted, message):
    t = mark(_make(), permission)
    assert denied_message(t, granted) == message


def test_memory_tools_are_the_write_tools():
    from gotham.application.earnings import memory

    builders = [
        memory.build_remember_alias_tool,
        memory.build_remember_layout_tool,
        memory.build_remember_currency_tool,
        memory.build_remember_period_tool,
    ]
    assert {permission_of(b("0000320193")) for b in builders} == {ToolPermission.WRITE}

    from gotham.application.earnings.tools import build_pi_tools
    from gotham.application.filings.tools.review import build_review_tools
    from gotham.harness.tools.documents import build_mda_tools

    for t in [*build_pi_tools("doc\n"), *build_review_tools([]), *build_mda_tools("x")]:
        assert permission_of(t) is ToolPermission.READ, t.name
