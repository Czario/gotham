"""Recovery decides retry/escalate from the exception's TYPE (HAR-7, D-87)."""

from __future__ import annotations

import pytest

from gotham.domain.errors import (
    AgentContextOverflowError,
    AgentProviderError,
    ConfigError,
    ProviderError,
)
from gotham.harness.orchestration.deadline import JobBudgetExceededError
from gotham.harness.orchestration.failure_rules import classify_exception
from gotham.harness.orchestration.recovery import with_recovery
from gotham.harness.tracing.hooks import with_hooks


class AutoReconnect(Exception):  # named like pymongo's, which harness cannot import
    pass


class _HTTPError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.response = type("R", (), {"status_code": status})()


@pytest.mark.parametrize(
    ("exc", "action"),
    [
        (TypeError("unsupported operand type(s) for +: 'int' and 'str'"), "escalate"),
        (KeyError("income_statement"), "escalate"),
        (ModuleNotFoundError("No module named 'x'"), "escalate"),
        (TimeoutError("Read timed out"), "retry"),
        (ConnectionResetError(54, "Connection reset by peer"), "retry"),
        (AutoReconnect("connection pool paused"), "retry"),
        (_HTTPError(503), "retry"),
        (_HTTPError(429), "retry"),
        (_HTTPError(400), None),
        (ProviderError("rate limited"), "retry"),
        (AgentProviderError("bad request", retryable=False), "escalate"),
        (AgentContextOverflowError("too long"), "escalate"),
        (ConfigError("MODEL_NAME missing"), "escalate"),
        (JobBudgetExceededError("job deadline exceeded after 3600s"), "escalate"),
        (ValueError("duplicate accession 0000320193-24-000429"), None),
        (RuntimeError("Service Temporarily Unavailable"), None),
    ],
)
def test_classify_exception_by_type(exc, action):
    assert (classify_exception(exc) or {}).get("action") == action


def test_a_wrapped_cause_is_classified():
    try:
        try:
            raise TimeoutError("read timed out")
        except TimeoutError as inner:
            raise RuntimeError("fetch failed") from inner
    except RuntimeError as outer:
        assert classify_exception(outer)["action"] == "retry"


def _node(name, raises):
    def fn(state):
        fn.calls += 1
        if fn.calls <= len(raises) and raises[fn.calls - 1] is not None:
            raise raises[fn.calls - 1]
        return {**state, "status": "ok"}

    fn.calls = 0
    fn.__name__ = name
    return fn


class _Judge:
    def __init__(self, action="retry"):
        self.prompts, self.action = [], action

    def invoke(self, prompt):
        self.prompts.append(prompt)
        return f'{{"action": "{self.action}", "reason": "llm judge"}}'


def test_permanent_error_escalates_without_the_judge():
    node, judge = _node("extract", [KeyError("broken")]), _Judge()
    res = with_recovery(with_hooks(node), chat_llm=judge, max_attempts=3)(
        {"status": "v"}
    )
    assert res["status"] == "failed" and node.calls == 1 and judge.prompts == []
    assert res["_issues"][0]["kind"] == "exception"


def test_transient_error_is_retried_without_the_judge():
    node, judge = _node("fetch", [TimeoutError("t/o"), None]), _Judge()
    res = with_recovery(with_hooks(node), chat_llm=judge, max_attempts=3)(
        {"status": "v"}
    )
    assert res["status"] == "ok" and node.calls == 2 and judge.prompts == []
    assert "_raised_exception" not in res and "_failure" not in res


def test_accession_number_with_429_is_not_a_rate_limit():
    node = _node(
        "persist", [ValueError("duplicate accession 0000320193-24-000429")] * 3
    )
    judge = _Judge(action="escalate")
    res = with_recovery(with_hooks(node), chat_llm=judge, max_attempts=3)(
        {"status": "v"}
    )
    assert (
        node.calls == 1 and len(judge.prompts) == 1
    )  # unknown type: the judge decides
    assert res["status"] == "failed"


def test_stale_markers_do_not_make_a_semantic_failure_retryable():
    calls = []

    def semantic(state):
        calls.append(1)
        return {**state, "status": "failed", "error": "Nothing to write"}

    semantic.__name__ = "decide"
    stale = {"status": "v", "_raised_exception": True, "_failure": {"action": "retry"}}
    res = with_recovery(with_hooks(semantic), chat_llm=_Judge(), max_attempts=3)(stale)
    assert len(calls) == 1 and res["_issues"][-1]["kind"] == "semantic"
