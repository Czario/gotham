"""harness/tools/schema.py: gotham's ``Tool`` behaves as LangChain's tools did.

The goldens were recorded from LangChain's ``@tool`` / ``StructuredTool``
(C8e, D-58): the schema sent to providers, descriptions, validation errors
and what the function is called with. ``Tool`` must reproduce them.
"""

from __future__ import annotations

from typing import Optional

import pytest

from gotham.harness.tools.schema import Tool, to_openai_tools, tool
from tests.support.golden import assert_golden_json

CALLS: list[dict] = []


def scalars(text: str, count: int, ratio: float, strict: bool) -> str:
    """Scalars, all required."""
    CALLS.append({"text": text, "count": count, "ratio": ratio, "strict": strict})
    return "ok"


def defaults(
    query: str,
    limit: int = 5,
    scale: float = 1.0,
    mode: str = "fast",
    flag: bool = False,
    page: Optional[int] = None,
    note: Optional[str] = None,
    tags: Optional[list[str]] = None,
) -> str:
    """Search with defaults.

    Args:
        query: what to look for.

    Indented docstring lines stay as they are.
    """
    CALLS.append(
        {"query": query, "limit": limit, "page": page, "tags": tags, "flag": flag}
    )
    return "ok"


def rows(items: list[dict], title: str = "") -> int:
    """Rows of objects, and a parameter named title."""
    CALLS.append({"items": items, "title": title})
    return len(items)


def no_args() -> str:
    """Takes nothing."""
    CALLS.append({})
    return "nothing"


def single(text: str) -> str:
    """One string."""
    CALLS.append({"text": text})
    return text.upper()


FUNCS = [scalars, defaults, rows, no_args, single]
INPUTS = [
    {},
    {"text": "a", "count": "5", "ratio": 2, "strict": "true"},
    {"query": "q", "limit": "7", "unknown": 1},
    {"query": 5},
    {"items": [{"a": 1}], "title": "T"},
    {"items": "nope"},
    "plain string",
    {"text": None},
]


def _describe(make):
    out = {}
    for func in FUNCS:
        t = make(func)
        entry = {"name": t.name, "description": t.description, "schema": None}
        entry["schema"] = _schema(t)
        runs = []
        for tool_input in INPUTS:
            CALLS.clear()
            try:
                result = t.invoke(tool_input)
                runs.append({"in": tool_input, "out": result, "called": list(CALLS)})
            except Exception as exc:  # noqa: BLE001
                runs.append({"in": tool_input, "error": f"{type(exc).__name__}: {exc}"})
        entry["runs"] = runs
        out[func.__name__] = entry
    return out


def _schema(t):
    if isinstance(t, Tool):
        return t.openai_schema()
    from langchain_core.utils.function_calling import convert_to_openai_tool

    return convert_to_openai_tool(t)


def _made(kind):
    """How the code base builds tools: decorator, or from_function + renames."""
    if kind == "decorator":
        return lambda f: tool(f)
    if kind == "named":
        return lambda f: Tool.from_function(
            f, name=f"{f.__name__}_x", description="  Given description.  "
        )

    def emptied(f):
        t = tool(f)
        t.name = "renamed_after"
        t.description = None
        return t

    return emptied


@pytest.mark.parametrize("kind", ["decorator", "named", "emptied"])
def test_tools_match_langchain(kind):
    assert_golden_json(f"tools/schema_parity_{kind}.json", _describe(_made(kind)))


def test_a_function_without_docstring_needs_a_description():
    def bare(x: int) -> int:
        return x

    with pytest.raises(ValueError, match="must have a docstring"):
        tool(bare)
    assert Tool.from_function(bare, description="d").invoke({"x": "3"}) == 3


def test_to_openai_tools_passes_other_objects_through():
    raw = {"type": "function", "function": {"name": "f"}}
    t = tool(single)
    assert to_openai_tools([t, raw]) == [t.openai_schema(), raw]
    assert t.args == {"text": {"title": "Text", "type": "string"}}
    assert repr(t) == "Tool(name='single')"
