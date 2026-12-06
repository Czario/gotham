"""HAR-15b (D-92): structured tool arguments are typed JSON, not strings."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from gotham.harness.tools.schema import JsonArray, JsonObject, loads_if_str, tool


@tool
def place(rows_json: JsonArray, meta_json: JsonObject = None) -> str:  # type: ignore[assignment]
    """Place rows."""
    return f"{len(rows_json)} rows, meta={meta_json}"


def _params(t):
    return t.openai_schema()["function"]["parameters"]["properties"]


def test_schema_declares_arrays_and_objects():
    props = _params(place)
    assert props["rows_json"]["type"] == "array"
    assert props["rows_json"]["items"]["type"] == "object"
    assert props["meta_json"]["type"] == "object"


def test_typed_values_and_legacy_json_strings_are_both_accepted():
    assert place.invoke({"rows_json": [{"concept": "a"}]}) == "1 rows, meta=None"
    assert (
        place.invoke(
            {
                "rows_json": '[{"concept": "a"}, {"concept": "b"}]',
                "meta_json": '{"k": 1}',
            }
        )
        == "2 rows, meta={'k': 1}"
    )


@pytest.mark.parametrize("bad", ["[not json", '{"a": 1}', "[1, 2]"])
def test_malformed_arguments_are_rejected_before_the_tool_runs(bad):
    with pytest.raises(ValidationError):
        place.invoke({"rows_json": bad})


def test_loads_if_str():
    assert loads_if_str('{"a": 1}') == {"a": 1}
    assert loads_if_str([1]) == [1]


@pytest.mark.parametrize("module", ["filings_loop", "earnings_loop"])
def test_finalize_tools_take_an_object(module):
    import importlib

    mod = importlib.import_module(f"gotham.harness.loop.{module}")
    fin = mod._build_finalize_tool("finalize_x", "Finish.")
    props = _params(fin)
    assert props["result_json"]["type"] == "object"
    assert "JSON string" not in (fin.description or "")
