"""HAR-14 (D-95): the dev LLM cache key covers the bound tools and the model."""

from __future__ import annotations

from gotham.harness.tools.schema import tool
from gotham.infrastructure.llm.cache import CachedLLM


@tool
def search(query: str) -> str:
    """Search."""
    return query


@tool
def lookup(key: str) -> str:
    """Look up."""
    return key


class _Model:
    def __init__(self):
        self.calls = 0
        self.tools = None

    def bind_tools(self, tools, **_):
        bound = _Model()
        bound.tools = [t.name for t in tools]
        bound.parent = self
        return bound

    def invoke(self, prompt):
        owner = getattr(self, "parent", self)
        owner.calls += 1
        return f"reply {owner.calls} tools={self.tools}"


def test_same_prompt_with_other_tools_is_a_miss(tmp_path):
    model = _Model()
    cached = CachedLLM(model, "deepseek:deepseek-chat", str(tmp_path))
    a = cached.bind_tools([search]).invoke("hi")
    b = cached.bind_tools([lookup]).invoke("hi")
    again = cached.bind_tools([search]).invoke("hi")
    plain = cached.invoke("hi")
    assert a != b and again == a
    assert model.calls == 3  # search, lookup, unbound
    assert "tools=None" in plain


def test_other_model_is_a_miss(tmp_path):
    model = _Model()
    CachedLLM(model, "deepseek:deepseek-chat", str(tmp_path)).invoke("hi")
    CachedLLM(model, "deepseek:deepseek-reasoner", str(tmp_path)).invoke("hi")
    assert model.calls == 2


def test_tool_schema_changes_change_the_key(tmp_path):
    @tool
    def search(query: str, limit: int = 5) -> str:  # same name, new argument
        """Search."""
        return query

    model = _Model()
    cached = CachedLLM(model, "m", str(tmp_path))
    cached.bind_tools([globals()["search"]]).invoke("hi")
    cached.bind_tools([search]).invoke("hi")
    assert model.calls == 2
