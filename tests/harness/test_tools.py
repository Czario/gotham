"""Tool tests: schemas, argument validation, permissions, large outputs.

There is no central tool registry; each agent builds its tools in a closure.
These tests pin each toolset (names + argument schemas) as golden files, check
argument validation, record which tools have side effects (the closest thing
to a permission model), and check how large outputs are bounded.
"""

from __future__ import annotations

import json

import mongomock
import pytest
from pydantic import ValidationError

from tests.support.golden import assert_golden_json

DOC = "\n".join(
    [
        "EXHIBIT 99.1",
        "ACME CORP REPORTS FIRST QUARTER 2024 RESULTS",
        "CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS",
        "(In millions, except per share data)",
        "Three Months Ended March 31, 2024",
        "Revenue 1,234",
        "Cost of revenue (500)",
        "Net income 300",
    ]
    + [f"filler line {i} " + "y" * 600 for i in range(200)]
)


def _schemas(tools) -> dict:
    from gotham.harness.tools.registry import ToolRegistry

    # the loops look tools up by name, first match wins: names must be unique
    assert ToolRegistry(tools).duplicate_names() == []
    out = {}
    for t in tools:
        schema = (
            t.args_schema.model_json_schema()
            if hasattr(t.args_schema, "model_json_schema")
            else t.args
        )
        out[t.name] = {
            "description_first_line": (t.description or "")
            .strip()
            .splitlines()[0][:160],
            "args": {
                k: {
                    kk: vv for kk, vv in v.items() if kk in ("type", "default", "anyOf")
                }
                for k, v in (schema.get("properties") or {}).items()
            },
            "required": sorted(schema.get("required") or []),
        }
    return out


# ── toolset snapshots ────────────────────────────────────────────────────────


def test_earnings_extraction_toolset_schema():
    from gotham.application.earnings.tools import build_pi_tools

    assert_golden_json(
        "tools/earnings_pi_tools.json", _schemas(build_pi_tools(DOC, cik="1"))
    )


def test_earnings_toolset_without_cashflow_tools():
    from gotham.application.earnings.tools import build_pi_tools

    full = {t.name for t in build_pi_tools(DOC)}
    reduced = {t.name for t in build_pi_tools(DOC, include_cashflow_tools=False)}
    assert_golden_json(
        "tools/earnings_cashflow_tool_names.json", sorted(full - reduced)
    )


def test_earnings_memory_toolset_schema():
    from gotham.application.earnings import memory

    draft = memory.MemoryDraft(cik="1")
    tools = [
        memory.build_remember_alias_tool(draft),
        memory.build_remember_layout_tool(draft),
        memory.build_remember_currency_tool(draft),
    ]
    assert_golden_json("tools/earnings_memory_tools.json", _schemas(tools))


@pytest.mark.parametrize("mode", ["new_company", "existing_company", "no_new_concept"])
def test_filings_hierarchy_toolset_per_mode(mode):
    from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

    stored = (
        []
        if mode == "new_company"
        else [
            {
                "concept": "us-gaap:Revenues",
                "label": "Revenue",
                "path": "001",
                "order_key": "a",
            }
        ]
    )
    filing = [{"concept": "us-gaap:Revenues", "label": "Revenue", "value": 1.0}]
    tools = build_unified_hierarchy_tools(
        stored,
        filing,
        {},
        statement_type="income",
        form_type="10-Q",
        company_cik="1",
        no_new_concept=(mode == "no_new_concept"),
    )
    assert_golden_json(f"tools/filings_hierarchy_{mode}.json", _schemas(tools))


def test_filings_document_and_review_toolsets():
    from gotham.harness.tools.documents import build_mda_tools
    from gotham.application.filings.tools.html_table import build_html_table_tools
    from gotham.application.filings.tools.review import build_review_tools
    from gotham.application.company_profile.agent import build_profile_document_tools

    assert_golden_json(
        "tools/filings_misc_toolsets.json",
        {
            "mda": _schemas(build_mda_tools(DOC)),
            "review": _schemas(build_review_tools([])),
            "html_tables": _schemas(
                build_html_table_tools(html_text="<table><tr><td>1</td></tr></table>")
            ),
            "company_profile": _schemas(build_profile_document_tools(DOC)),
        },
    )


# ── argument validation ──────────────────────────────────────────────────────


def _tool(name, tools):
    return next(t for t in tools if t.name == name)


def test_typed_arguments_are_validated_by_schema():
    from gotham.application.earnings.tools import build_pi_tools

    read_lines = _tool("read_lines", build_pi_tools(DOC))
    with pytest.raises(ValidationError):
        read_lines.invoke({"start": "one", "end": 5})


def test_out_of_range_read_is_reported_not_raised():
    from gotham.application.earnings.tools import build_pi_tools

    out = _tool("read_lines", build_pi_tools(DOC)).invoke(
        {"start": 10_000, "end": 10_010}
    )
    assert isinstance(out, str) and out  # message, no exception


def test_structured_arguments_are_validated_before_the_tool_runs():
    """HAR-15b fixed (D-92): hierarchy tools declare arrays/objects; a
    malformed payload is a validation error (the model sees "Tool error: ...")
    and never reaches the tool; a JSON string is still accepted."""
    from pydantic import ValidationError

    from gotham.application.filings.tools.hierarchy import build_unified_hierarchy_tools

    tools = build_unified_hierarchy_tools(
        [], [{"concept": "a", "label": "A"}], {}, statement_type="income"
    )
    propose = _tool("propose_hierarchy", tools)
    params = propose.openai_schema()["function"]["parameters"]["properties"]
    assert params["rows_json"]["type"] == "array"
    with pytest.raises(ValidationError, match="invalid JSON"):
        propose.invoke({"rows_json": "{not json", "dims_json": []})
    with pytest.raises(ValidationError):
        propose.invoke({"rows_json": {"concept": "a"}, "dims_json": []})
    ok = propose.invoke(
        {"rows_json": '[{"concept": "a", "parent": null}]', "dims_json": "[]"}
    )
    assert isinstance(ok, str)


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("1 + 2 * 3", "7"),
        ("1,000 / 4", "250"),
        ("$5 - 2", "3"),
        ("2 ** 10", "Unsupported operator"),
        ("__import__('os').system('true')", "Error evaluating"),
        ("open('/etc/passwd')", "Error evaluating"),
    ],
)
def test_calculator_is_sandboxed(expr, expected):
    from gotham.application.earnings.tools import build_pi_tools

    out = _tool("calculate", build_pi_tools(DOC)).invoke({"expression": expr})
    assert expected in out


def test_company_profile_grep_runs_model_supplied_regex():
    """Unlike EA search (substring), the profile tool compiles the model's
    pattern as a regex (audit SEC-4: ReDoS exposure)."""
    from gotham.application.company_profile.agent import build_profile_document_tools

    tools = build_profile_document_tools(DOC)
    grep = next(t for t in tools if t.name == "grep")
    assert "Revenue" in grep.invoke({"pattern": r"Rev\w+"})


# ── permissions / side effects ───────────────────────────────────────────────

READ_ONLY_EA_TOOLS_NOTE = "every build_pi_tools tool is read-only (no DB writes)"


def test_earnings_document_tools_do_not_write(monkeypatch):
    """Run every zero-risk EA tool with plausible args; none touch Mongo."""
    from gotham.application.earnings import tools as tools_mod
    from gotham.infrastructure.storage.mongo import earnings_values as normalize

    client = mongomock.MongoClient()
    monkeypatch.setattr(normalize, "_client", client)
    writes = []
    for name in (
        "insert_one",
        "insert_many",
        "update_one",
        "update_many",
        "delete_one",
        "delete_many",
        "bulk_write",
    ):
        orig = getattr(mongomock.collection.Collection, name)

        def spy(self, *a, _orig=orig, _n=name, **k):
            writes.append((_n, self.name))
            return _orig(self, *a, **k)

        monkeypatch.setattr(mongomock.collection.Collection, name, spy)

    for t in tools_mod.build_pi_tools(DOC, cik="1"):
        props = (
            (t.args_schema.model_json_schema().get("properties") or {})
            if t.args_schema
            else {}
        )
        args = {}
        for k, v in props.items():
            ty = v.get("type") or (v.get("anyOf") or [{}])[0].get("type")
            args[k] = {
                "integer": 1,
                "number": 1.0,
                "string": "Revenue",
                "boolean": False,
                "array": [],
                "object": {},
            }.get(ty, "x")
        try:
            t.invoke(args)
        except Exception:  # noqa: BLE001 - only side effects matter here
            pass
    assert writes == []


def test_memory_tools_only_stage_until_the_save(monkeypatch):
    """EA-6 fixed (D-96): remember_* tools stage into the run's draft; nothing
    reaches Mongo until the save step commits it."""
    from gotham.application.earnings import memory

    db = mongomock.MongoClient()["mem"]
    monkeypatch.setattr(memory, "_get_db", lambda: db)
    draft = memory.MemoryDraft.for_cik("0000000001")
    tool = memory.build_remember_alias_tool(draft)
    reply = tool.invoke({"filing_label": "Net sales", "canonical": "Revenue"})
    assert reply.startswith("Noted")
    assert db[memory._COMPANY_COL].find_one({"cik": "0000000001"}) is None
    assert draft.items[0]["type"] == "label_alias"


def test_memory_alias_text_has_no_length_cap(monkeypatch):
    from gotham.application.earnings import memory

    db = mongomock.MongoClient()["mem"]
    monkeypatch.setattr(memory, "_get_db", lambda: db)
    long_label = "L" * 5000
    draft = memory.MemoryDraft.for_cik("1")
    memory.build_remember_alias_tool(draft).invoke(
        {"filing_label": long_label, "canonical": "Revenue"}
    )
    assert long_label in draft.items[0]["text"]


# ── large outputs ────────────────────────────────────────────────────────────


def test_earnings_read_lines_truncates_each_line():
    from gotham.application.earnings.tools import build_pi_tools

    out = _tool("read_lines", build_pi_tools(DOC)).invoke({"start": 9, "end": 12})
    assert max(len(line) for line in out.splitlines()) <= 520


def test_earnings_search_bounds_result_blocks():
    from gotham.application.earnings.tools import build_pi_tools

    out = _tool("search", build_pi_tools(DOC)).invoke({"query": "filler"})
    assert_golden_json(
        "tools/earnings_search_bounds.json",
        {
            "chars": len(out),
            "lines": out.count("\n") + 1,
            "max_line": max(map(len, out.splitlines())),
        },
    )


_CALCULATOR_INPUTS = [
    "1 + 2 * 3",
    "1,000 / 4",
    "$5 - 2",
    "2 ** 10",
    "(1/0) ** 2",
    "1/0",
    "7 / 2",
    "2.0 * 3",
    "-(175,685)",
    "(175,685)",
    "(1,234.5) + 1",
    "+-3",
    "not 1",
    "~1",
    "x + 1",
    "__import__('os')",
    "1 +",
    "",
    "True + 1",
    "'a'",
    "3 % 2",
    "10 // 3",
    "1e3",
    "0.1 + 0.2",
    "(2)",
]


def test_calculator_outputs_per_tool():
    """Every calculator tool's exact reply (results and error text) per input.

    Earnings ``calculate``/``compute`` and filings ``verify_math`` differ on
    purpose-or-not (paren-negative numbers, ``$``, int vs float, error text);
    C6 moved them onto one evaluator and this golden proves nothing changed.
    """
    from gotham.application.earnings.tools import build_pi_tools
    from gotham.application.filings.tools.review import build_review_tools

    tools = {t.name: t for t in build_pi_tools("doc\n")}
    tools["verify_math"] = build_review_tools([])[-1]
    out = {
        expr: {
            name: tools[name].invoke({"expression": expr})
            for name in ("calculate", "compute", "verify_math")
        }
        for expr in _CALCULATOR_INPUTS
    }
    assert_golden_json("tools/calculator_outputs.json", out)
