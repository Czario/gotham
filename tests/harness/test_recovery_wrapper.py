"""Characterization: ``with_recovery`` edge cases (C10).

A node that returns ``None`` keeps the incoming state; a non-dict result is
a semantic failure (never retried); a transient failure is retried and the
issue log rides along on the later success.
"""

from __future__ import annotations

from gotham.harness.orchestration.recovery import with_recovery


def test_none_result_keeps_the_state():
    wrapped = with_recovery(lambda state: None)
    assert wrapped({"status": "validated", "x": 1}) == {"status": "validated", "x": 1}


def test_non_dict_result_fails_without_retry():
    calls = []

    def node(state):
        calls.append(1)
        return "oops"

    node.__name__ = "persist"
    out = with_recovery(node, max_attempts=3)({"status": "validated"})
    assert calls == [1]
    assert out["status"] == "failed"
    assert out["error"] == "persist returned a non-dict result"
    assert out["_issues"] == [
        {
            "node": "persist",
            "error": "persist returned a non-dict result",
            "attempt": 1,
            "kind": "semantic",
        }
    ]


def test_transient_failure_is_retried_and_the_issue_is_kept():
    calls = []

    def node(state):
        calls.append(dict(state))
        if len(calls) == 1:
            return {
                **state,
                "status": "failed",
                "error": "fetch raised: Read timed out",
                "_raised_exception": True,
            }
        return {**state, "status": "fetched"}

    node.__name__ = "fetch"
    out = with_recovery(node, max_attempts=2)({"status": "validated"})
    assert out["status"] == "fetched"
    assert calls[1]["error"] is None and calls[1]["status"] == "validated"
    assert out["_issues"] == [
        {
            "node": "fetch",
            "error": "fetch raised: Read timed out",
            "attempt": 1,
            "kind": "exception",
        }
    ]
