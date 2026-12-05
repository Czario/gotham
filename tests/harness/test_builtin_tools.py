"""harness/tools/builtin.py: the shared artifact, memory and loop-exit tools."""

from __future__ import annotations

from gotham.harness.tools.schema import tool

from gotham.harness.tools.builtin import (
    InMemoryArtifactService,
    InMemoryMemoryService,
    build_adk_load_artifacts_tool,
    build_adk_load_memory_tool,
    wrap_custom_function_tool,
)


def test_artifacts_fall_back_to_the_default_session_and_pick_versions():
    svc = InMemoryArtifactService()
    assert svc.save_artifact("doc", "v0") == 0
    assert svc.save_artifact("doc", "v1") == 1
    svc.save_artifact("only_here", {"a": 1}, session_id="s1")
    assert svc.load_artifact("doc", session_id="s1") == "v1"  # default bucket
    assert svc.load_artifact("doc", version=0) == "v0"
    assert svc.load_artifact("doc", version=9) == "v1"
    assert svc.load_artifact("missing") is None
    assert svc.list_artifact_keys(session_id="s1") == ["doc", "only_here"]


def test_load_artifacts_replies():
    svc = InMemoryArtifactService()
    svc.save_artifact("text", "plain words")
    svc.save_artifact("rows", [1, 2])
    t = build_adk_load_artifacts_tool(svc)
    assert t.invoke({"artifact_names": "text, rows, nope"}) == (
        "=== Artifact: text ===\nplain words\n\n"
        "=== Artifact: rows ===\n[\n  1,\n  2\n]\n\n"
        "=== Artifact 'nope' NOT FOUND (available: ['rows', 'text']) ==="
    )


def test_memory_is_filtered_by_cik_and_scored():
    svc = InMemoryMemoryService()
    svc.add_memory(cik="1", category="alias", content="Net sales means revenue")
    svc.add_memory(cik="2", category="alias", content="revenue elsewhere")
    svc.add_memory(cik="", category="note", content="global revenue rule")
    assert [m["cik"] for m in svc.search_memory("revenue", cik="1")] == ["1", ""]
    assert len(svc.search_memory("")) == 3  # no tokens: everything scores 1
    assert svc.search_memory("zzz") == []
    t = build_adk_load_memory_tool(svc, cik="1")
    assert t.invoke({"query": "net sales"}) == (
        "Found 1 memory record(s):\n- [alias] Net sales means revenue"
    )


def test_wrap_custom_function_tool_names_and_describes():
    def lookup(term: str) -> str:
        """Look a term up."""
        return term.upper()

    wrapped = wrap_custom_function_tool(lookup, name="find", description="Find it.")
    assert (wrapped.name, wrapped.description) == ("find", "Find it.")
    assert wrapped.invoke({"term": "x"}) == "X"

    @tool
    def echo(x: str) -> str:
        """Echo."""
        return x

    same = wrap_custom_function_tool(echo, name="say", description="Say it.")
    assert same is echo and (echo.name, echo.description) == ("say", "Say it.")
