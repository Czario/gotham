"""harness/tools/{caps,registry}.py: the tool execution both loops share (C6)."""

from __future__ import annotations

import pytest

from gotham.harness.tools.caps import DEFAULT_TOOL_RESULT_CAP, cap_tool_result
from gotham.harness.tools.registry import ToolRegistry


class _Tool:
    def __init__(self, name, fn):
        self.name, self._fn = name, fn

    def invoke(self, args):
        return self._fn(args)


@pytest.mark.parametrize(
    ("name", "result", "out"),
    [
        ("read_lines", "x" * 10, "x" * 10),
        ("read_lines", "x" * 11, "x" * 10 + "\n... (truncated)"),
        ("other", "y" * 5, "y" * 5),
        ("other", "y" * 6, "y" * 5 + "\n... (truncated)"),
        ("other", {"not": "a string"}, {"not": "a string"}),
    ],
)
def test_cap_tool_result(name, result, out):
    assert cap_tool_result(name, result, {"read_lines": 10}, default=5) == out


def test_default_cap_is_8000():
    assert DEFAULT_TOOL_RESULT_CAP == 8_000
    assert cap_tool_result("t", "z" * 8_000, {}) == "z" * 8_000
    assert cap_tool_result("t", "z" * 8_001, {}).endswith("\n... (truncated)")


def test_registry_invokes_the_first_tool_with_a_name():
    reg = ToolRegistry(
        [_Tool("a", lambda args: f"first {args}"), _Tool("a", lambda args: "second")]
    )
    result, seconds = reg.invoke("a", {"k": 1})
    assert result == "first {'k': 1}"
    assert seconds >= 0.0
    assert reg.get("a") is reg.tools[0]
    assert reg.names == ["a", "a"]
    assert reg.duplicate_names() == ["a"]


def test_registry_reports_tool_errors_and_unknown_tools():
    def boom(args):
        raise ValueError("exploded")

    reg = ToolRegistry([_Tool("b", boom)])
    assert reg.invoke("b", {})[0] == "Tool error: exploded"
    assert reg.invoke("nope", {}) == ("Unknown tool: nope", 0.0)
    assert reg.get("nope") is None


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_registry_lets_interrupts_through(exc):
    def stop(args):
        raise exc()

    with pytest.raises(exc):
        ToolRegistry([_Tool("s", stop)]).invoke("s", {})
