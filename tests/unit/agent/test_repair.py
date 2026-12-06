"""Tests for recovery error classification."""


def test_recovery_classifies_transient_and_permanent_errors_deterministically():
    from gotham.harness.orchestration.failure_rules import (
        classify_node_error as _classify_error_deterministically,
    )
    from gotham.harness.orchestration.recovery import with_recovery

    assert (
        _classify_error_deterministically("TimeoutError: request timed out")["action"]
        == "retry"
    )
    assert (
        _classify_error_deterministically("KeyError: 'missing_key'")["action"]
        == "escalate"
    )
    assert _classify_error_deterministically("SomeNovelAmbiguousFailure") is None

    judge_calls = []

    class _JudgeLLM:
        def invoke(self, prompt):
            judge_calls.append(prompt)
            return '{"action": "retry", "reason": "llm judge"}'

    attempts = []

    def _permanent_fail_node(state):
        attempts.append(1)
        return {
            **state,
            "status": "failed",
            "error": "KeyError: 'broken'",
            "_raised_exception": True,
        }

    wrapped = with_recovery(_permanent_fail_node, chat_llm=_JudgeLLM(), max_attempts=3)
    res = wrapped({"status": "validated"})
    assert res["status"] == "failed"
    assert len(attempts) == 1
    assert judge_calls == []
