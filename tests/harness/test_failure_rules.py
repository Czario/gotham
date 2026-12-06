"""Retry and escalate outcomes for failure texts (C10, HAR-7).

``tests/golden/harness/failure_rules.json`` was recorded before C10 moved the
rules: for every text, what the node recovery wrapper decided and whether
the earnings worker would re-queue the job. The provider texts are the ones
the clients really raise (``tests/golden/providers/error_*.json``), wrapped
the way the loops, ``hooks.with_hooks`` and the worker wrap them. KB-16
(substring matching, ``429`` inside an accession number) and KB-18 (context
overflow re-queued) are part of the table and stay until Stage 5.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.support.golden import assert_golden_json

_PROVIDERS = Path(__file__).resolve().parents[1] / "golden" / "providers"

FIXED = [
    "",
    "unknown error",
    "persist raised: unsupported operand type(s) for +: 'int' and 'str'",
    "persist raised: TypeError: bad operand",
    "persist raised: duplicate accession 0000320193-24-000429",
    "fetch raised: Read timed out",
    "fetch raised: HTTPSConnectionPool(host='www.sec.gov', port=443): Read timed out. (read timeout=30)",
    "fetch raised: ('Connection aborted.', ConnectionResetError(54, 'Connection reset by peer'))",
    "persist raised: localhost:27017: [Errno 61] Connection refused, Timeout: 30s, Topology Description: ...",
    "persist raised: E11000 duplicate key error collection: gotham.values index: _id_",
    "AutoReconnect: connection pool paused",
    "ServerSelectionTimeoutError: No servers found yet",
    "llm provider failed: badrequesterror: maximum context length is 131072 tokens",
    "extract raised: KeyError: 'income_statement'",
    "decide raised: ModuleNotFoundError: No module named 'x'",
    "Nothing to write for AAPL",
    "Service Temporarily Unavailable",
    "HTTP 402 Payment Required",
    "Unauthorized",
]


def _provider_errors() -> list[tuple[str, str]]:
    out = []
    for path in sorted(_PROVIDERS.glob("error_*.json")):
        data = json.loads(path.read_text())
        err = data.get("error", data)
        out.append((err["type"], err["text"]))
    return out


def texts() -> list[str]:
    out = list(FIXED)
    for name, text in _provider_errors():
        out += [
            f"extract raised: LLM provider failed at agent call: {name}: {text}",
            f"AgentProviderError: LLM provider failed at extraction step 1: {name}: {text}",
            f"{name}: {text}",
        ]
    return out


def _rules():
    from gotham.harness.orchestration.failure_rules import (
        classify_node_error,
        job_is_retryable,
    )

    return classify_node_error, job_is_retryable


def test_outcomes_are_unchanged():
    classify, retryable = _rules()
    table = [
        {"text": t, "recovery": classify(t), "job_retryable": retryable(t)}
        for t in texts()
    ]
    assert_golden_json("harness/failure_rules.json", table)
