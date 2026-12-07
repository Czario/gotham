"""Provider requests on the wire (C8: recorded before LangChain is removed).

Every chat / one-shot model the factory builds is pointed at a local fake
provider; the agent loops and one-shot clients then run against it. The
goldens hold, per request: method, path, headers (machine-specific values
masked) and the JSON body; and per run: what the loop got back (tool calls,
invalid tool calls with their error text) and its result.

Any replacement for the LangChain clients must send the same requests and
parse the same replies, or the diff goes to the owner (plan risk #2).
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from gotham.harness.tools.schema import tool

from tests.support.golden import assert_golden_json

pytestmark = pytest.mark.local_provider

_MASKED_HEADERS = {
    "host",
    "content-length",
    "x-stainless-os",
    "x-stainless-arch",
    "x-stainless-runtime-version",
}


class FakeProvider:
    """OpenAI-compatible and Ollama endpoints with scripted replies."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.replies: list[tuple[int, Any]] = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                headers = {
                    k.lower(): v
                    for k, v in self.headers.items()
                    if k.lower() not in _MASKED_HEADERS
                }
                if "user-agent" in headers:
                    headers["user-agent"] = re.sub(
                        r"\(.*?\)", "(<platform>)", headers["user-agent"]
                    )
                provider.requests.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "headers": dict(sorted(headers.items())),
                        "body": json.loads(raw or b"null"),
                    }
                )
                status, body = provider.replies.pop(0)
                stream = isinstance(body, list)
                payload = (
                    "".join(json.dumps(chunk) + "\n" for chunk in body)
                    if stream
                    else json.dumps(body)
                ).encode()
                self.send_response(status)
                self.send_header(
                    "content-type",
                    "application/x-ndjson" if stream else "application/json",
                )
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()


@pytest.fixture
def provider(monkeypatch):
    from gotham.infrastructure.config import earnings as ecfg
    from gotham.infrastructure.config import filings as fcfg

    fake = FakeProvider()
    for cfg in (fcfg, ecfg):
        monkeypatch.setattr(cfg, "GROQ_BASE_URL", f"{fake.url}/groq/v1")
        monkeypatch.setattr(cfg, "DEEPSEEK_BASE_URL", f"{fake.url}/deepseek/v1")
        monkeypatch.setattr(cfg, "OLLAMA_BASE_URL", f"{fake.url}/ollama")
        monkeypatch.setattr(cfg, "GROQ_API_KEY", "test-groq-key")
        monkeypatch.setattr(cfg, "DEEPSEEK_API_KEY", "test-deepseek-key")
        monkeypatch.setattr(cfg, "GROQ_REQUEST_TIMEOUT", 31.0)
        monkeypatch.setattr(cfg, "DEEPSEEK_REQUEST_TIMEOUT", 32.0)
        monkeypatch.setattr(cfg, "OLLAMA_NUM_CTX", 32768)  # HAR-2 default
        monkeypatch.setattr(cfg, "LLM_CACHE_ENABLED", False)
    monkeypatch.setattr(fcfg, "MODEL_NAME", "filings-model")
    monkeypatch.setattr(fcfg, "HIERARCHY_MODEL", "")
    monkeypatch.setattr(fcfg, "GUIDANCE_MODEL", "")
    monkeypatch.setattr(fcfg, "DEEPSEEK_THINKING", "")
    monkeypatch.setattr(fcfg, "DEEPSEEK_REASONING_EFFORT", "")
    monkeypatch.setattr(fcfg, "LLM_CHAT_MAX_RETRIES", 1)
    monkeypatch.setattr(ecfg, "GROQ_MODEL", "earnings-groq-model")
    monkeypatch.setattr(ecfg, "DEEPSEEK_MODEL", "earnings-deepseek-model")
    monkeypatch.setattr(ecfg, "OLLAMA_MODEL", "earnings-ollama-model")
    yield fake
    fake.close()


# ── replies ──────────────────────────────────────────────────────────────────


def _openai(message: dict, n: int) -> tuple[int, dict]:
    return 200, {
        "id": f"chatcmpl-{n}",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "m",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _openai_call(name: str, args: str, call_id: str) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


def _ollama_chat(message: dict) -> tuple[int, list]:
    return 200, [
        {
            "model": "m",
            "created_at": "2024-01-01T00:00:00Z",
            "message": message,
            "done": True,
            "done_reason": "stop",
            "total_duration": 1,
            "prompt_eval_count": 10,
            "eval_count": 5,
        }
    ]


def _ollama_generate(text: str) -> tuple[int, list]:
    return 200, [
        {
            "model": "m",
            "created_at": "2024-01-01T00:00:00Z",
            "response": text,
            "done": True,
            "done_reason": "stop",
        }
    ]


@tool
def search(query: str, limit: int = 5) -> str:
    """Search the document for a phrase."""
    return f"hit for {query} ({limit})"


@tool
def read_lines(start: int, end: int) -> str:
    """Read a range of lines."""
    return "line" * (end - start)


TOOLS = [search, read_lines]


def _openai_turns(finalize_name: str) -> list[tuple[int, Any]]:
    return [
        _openai(
            {
                "role": "assistant",
                "content": "looking",
                "tool_calls": [
                    _openai_call("search", '{"query": "revenue"}', "call_a"),
                    _openai_call("read_lines", "{not json", "call_b"),
                ],
            },
            1,
        ),
        _openai(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    _openai_call(
                        finalize_name,
                        json.dumps({"result_json": '{"ok": 1}'}),
                        "call_c",
                    )
                ],
            },
            2,
        ),
    ]


def _ollama_turns(finalize_name: str) -> list[tuple[int, Any]]:
    return [
        _ollama_chat(
            {
                "role": "assistant",
                "content": "looking",
                "tool_calls": [
                    {"function": {"name": "search", "arguments": {"query": "revenue"}}}
                ],
            }
        ),
        _ollama_chat(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": finalize_name,
                            "arguments": {"result_json": '{"ok": 1}'},
                        }
                    }
                ],
            }
        ),
    ]


# ── chat models through the agent loops ──────────────────────────────────────


def _run_filings(provider_name: str):
    from gotham.harness.loop import filings_loop
    from gotham.infrastructure.llm.factory import build_filings_chat_llm

    chat = build_filings_chat_llm(provider=provider_name)
    return filings_loop.run_agent_loop(
        'You are a filings agent. Return JSON like {"a": 1}.',
        "Review this filing.",
        list(TOOLS),
        ticker="ACME",
        max_steps=4,
        chat_llm=chat,
    )


def _run_earnings(provider_name: str, monkeypatch):
    from gotham.application.earnings.prompts import FINALIZE_DESCRIPTION
    from gotham.harness.loop import earnings_loop
    from gotham.infrastructure.config import earnings as ecfg

    monkeypatch.setattr(ecfg, "LLM_PROVIDER", provider_name)
    return earnings_loop.run_agent_loop(
        "You are an extraction agent.",
        "Extract the income statement.",
        list(TOOLS),
        ticker="ACME",
        max_steps=4,
        parse_final_result=lambda s: json.loads(s),
        # the extraction agent's contract, as production sends it (D-140)
        finalize_description=FINALIZE_DESCRIPTION,
    )


@pytest.mark.parametrize("loop", ["filings", "earnings"])
@pytest.mark.parametrize("provider_name", ["deepseek", "groq", "ollama"])
def test_agent_loop_requests(provider, monkeypatch, loop, provider_name):
    finalize_name = "finalize_review" if loop == "filings" else "finalize_extraction"
    provider.replies = (
        _ollama_turns(finalize_name)
        if provider_name == "ollama"
        else _openai_turns(finalize_name)
    )
    result = (
        _run_filings(provider_name)
        if loop == "filings"
        else _run_earnings(provider_name, monkeypatch)
    )
    assert_golden_json(
        f"providers/loop_{loop}_{provider_name}.json",
        {"result": result, "requests": provider.requests},
    )


def test_chat_reply_parsing(provider):
    """What the loops get back from an OpenAI-compatible reply (DeepSeek)."""
    from gotham.infrastructure.llm.factory import build_filings_chat_llm

    provider.replies = [_openai_turns("finalize_review")[0]]
    reply = build_filings_chat_llm(provider="deepseek").bind_tools(TOOLS).invoke("hi")
    assert_golden_json(
        "providers/chat_reply_parsing.json",
        {
            "content": reply.content,
            "tool_calls": reply.tool_calls,
            "invalid_tool_calls": reply.invalid_tool_calls,
            "usage_metadata": reply.usage_metadata,
        },
    )


def test_chat_retries_a_server_error(provider):
    from gotham.infrastructure.llm.factory import build_filings_chat_llm

    provider.replies = [
        (500, {"error": {"message": "boom"}}),
        _openai({"role": "assistant", "content": "fine"}, 1),
    ]
    reply = build_filings_chat_llm(provider="groq").invoke("hi")
    assert reply.content == "fine"
    assert_golden_json("providers/chat_retry.json", provider.requests)


# ── one-shot models ──────────────────────────────────────────────────────────


ONE_SHOT = {
    "filings_groq": dict(profile="filings", provider="groq"),
    "filings_groq_json": dict(profile="filings", provider="groq", format_json=True),
    "filings_deepseek": dict(profile="filings", provider="deepseek"),
    "earnings_deepseek_json": dict(
        profile="earnings", provider="deepseek", format_json=True
    ),
    "filings_ollama": dict(profile="filings", provider="ollama"),
    "filings_ollama_json": dict(profile="filings", provider="ollama", format_json=True),
    "earnings_ollama_timeout": dict(
        profile="earnings", provider="ollama", format_json=True, request_timeout=12.0
    ),
    "earnings_groq_schema": dict(
        profile="earnings",
        provider="groq",
        json_schema={"type": "object", "properties": {"a": {"type": "integer"}}},
    ),
}


def test_kb29_ollama_one_shot_rejects_a_json_schema(provider):
    from pydantic import ValidationError

    from gotham.infrastructure.llm.factory import build_llm

    with pytest.raises(ValidationError, match="Input should be '' or 'json'"):
        build_llm(profile="earnings", provider="ollama", json_schema={"type": "object"})


@pytest.mark.parametrize("name", sorted(ONE_SHOT))
def test_one_shot_requests(provider, name):
    from gotham.infrastructure.llm.factory import build_llm

    kwargs = ONE_SHOT[name]
    provider.replies = [
        _ollama_generate('{"a": 1}')
        if kwargs["provider"] == "ollama"
        else _openai({"role": "assistant", "content": '{"a": 1}'}, 1)
    ]
    out = build_llm(**kwargs).invoke("Summarize: revenue 10.")
    assert_golden_json(
        f"providers/one_shot_{name}.json", {"reply": out, "requests": provider.requests}
    )


def test_one_shot_deepseek_thinking(provider, monkeypatch):
    from gotham.infrastructure.config import filings as fcfg
    from gotham.infrastructure.llm.factory import build_llm

    monkeypatch.setattr(fcfg, "DEEPSEEK_THINKING", "enabled")
    monkeypatch.setattr(fcfg, "DEEPSEEK_REASONING_EFFORT", "high")
    provider.replies = [_openai({"role": "assistant", "content": "ok"}, 1)]
    build_llm(profile="filings", provider="deepseek").invoke("x")
    assert_golden_json("providers/one_shot_deepseek_thinking.json", provider.requests)


# ── replies in full, and provider errors ─────────────────────────────────────


def _reply_fields(reply) -> dict:
    out = {
        "content": reply.content,
        "tool_calls": reply.tool_calls,
        "invalid_tool_calls": reply.invalid_tool_calls,
        "usage_metadata": reply.usage_metadata,
        "response_metadata": reply.response_metadata,
    }
    for call in out["tool_calls"]:  # Ollama ids are random uuid4s
        if re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}", call["id"]
        ):
            call["id"] = "<uuid4>"
    return out


def test_ollama_reply_in_full(provider):
    """Ollama: string arguments holding JSON or Python literals are parsed."""
    from gotham.harness.models.messages import HumanMessage
    from gotham.infrastructure.llm.factory import build_filings_chat_llm

    provider.replies = [
        (
            200,
            [
                {
                    "model": "m",
                    "created_at": "2024-01-01T00:00:00Z",
                    "message": {"role": "assistant", "content": "part one, "},
                    "done": False,
                },
                {
                    "model": "m",
                    "created_at": "2024-01-01T00:00:01Z",
                    "message": {
                        "role": "assistant",
                        "content": "part two",
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "search",
                                    "arguments": {
                                        "query": "plain",
                                        "obj": '{"ok": 1}',
                                        "seq": "[1, 2]",
                                        "py": "{'a': 1}",
                                        "num": "7",
                                        "functionName": "search",
                                    },
                                }
                            }
                        ],
                    },
                    "done": True,
                    "done_reason": "stop",
                    "total_duration": 5,
                    "prompt_eval_count": 11,
                    "eval_count": 4,
                },
            ],
        )
    ]
    chat = build_filings_chat_llm(provider="ollama").bind_tools(TOOLS)
    reply = chat.invoke([HumanMessage(content="hi")])
    assert_golden_json("providers/reply_ollama.json", _reply_fields(reply))


def test_openai_reply_in_full(provider):
    from gotham.harness.models.messages import HumanMessage
    from gotham.infrastructure.llm.factory import build_filings_chat_llm

    status, body = _openai_turns("finalize_review")[0]
    body = {
        **body,
        "system_fingerprint": "fp_1",
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "prompt_tokens_details": {"cached_tokens": 3},
            "completion_tokens_details": {"reasoning_tokens": 2},
        },
    }
    provider.replies = [(status, body)]
    chat = build_filings_chat_llm(provider="deepseek").bind_tools(TOOLS)
    reply = chat.invoke([HumanMessage(content="hi")])
    assert_golden_json("providers/reply_openai.json", _reply_fields(reply))


ERRORS = {
    "auth_401": [(401, {"error": {"message": "Invalid API key", "code": "x"}})],
    "bad_request_400": [(400, {"error": {"message": "bad field"}})],
    "context_400": [
        (400, {"error": {"message": "too long", "code": "context_length_exceeded"}})
    ],
    "not_found_404": [(404, {"error": {"message": "no such model"}})],
    "rate_limit_429": [(429, {"error": {"message": "slow down"}})] * 2,
    "server_500": [(500, {"error": {"message": "boom"}})] * 2,
    "payment_402": [(402, {"error": {"message": "Insufficient Balance"}})],
}


def _error(fn) -> dict:
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - the error is what we record
        return {
            "type": type(exc).__name__,
            "bases": [c.__name__ for c in type(exc).__mro__[1:4]],
            "text": str(exc),
        }
    raise AssertionError("no error")


@pytest.mark.parametrize("case", sorted(ERRORS))
def test_openai_compatible_errors(provider, case):
    from gotham.harness.models.messages import HumanMessage
    from gotham.infrastructure.llm.factory import build_filings_chat_llm

    provider.replies = list(ERRORS[case])
    chat = build_filings_chat_llm(provider="groq")
    err = _error(lambda: chat.invoke([HumanMessage(content="hi")]))
    assert_golden_json(
        f"providers/error_openai_{case}.json",
        {"error": err, "attempts": len(provider.requests)},
    )


@pytest.mark.parametrize("case", ["404", "500"])
@pytest.mark.parametrize("kind", ["chat", "one_shot"])
def test_ollama_errors(provider, case, kind):
    from gotham.harness.models.messages import HumanMessage
    from gotham.infrastructure.llm.factory import build_filings_chat_llm, build_llm

    provider.replies = [(int(case), {"error": f"ollama says {case}"})]
    if kind == "chat":
        chat = build_filings_chat_llm(provider="ollama")
        err = _error(lambda: chat.invoke([HumanMessage(content="hi")]))
    else:
        err = _error(
            lambda: build_llm(profile="filings", provider="ollama").invoke("x")
        )
    assert_golden_json(
        f"providers/error_ollama_{kind}_{case}.json",
        {"error": err, "attempts": len(provider.requests)},
    )


def test_one_shot_error(provider):
    from gotham.infrastructure.llm.factory import build_llm

    provider.replies = [(401, {"error": {"message": "Invalid API key"}})]
    err = _error(lambda: build_llm(profile="earnings", provider="deepseek").invoke("x"))
    assert_golden_json("providers/error_one_shot_deepseek_401.json", err)


def test_deepseek_thinking_reasoning_is_sent_back_with_tool_calls(
    provider, monkeypatch
):
    """HAR-17 (D-94): in thinking mode DeepSeek needs the reasoning of a
    tool-calling turn sent back on the next request; plain turns stay as they
    were."""
    from gotham.infrastructure.config import filings as fcfg

    monkeypatch.setattr(fcfg, "DEEPSEEK_THINKING", "enabled")
    provider.replies = [
        _openai(
            {
                "role": "assistant",
                "content": None,
                "reasoning_content": "I should search for revenue first.",
                "tool_calls": [
                    _openai_call("search", '{"query": "revenue"}', "call_a")
                ],
            },
            1,
        ),
        _openai(
            {
                "role": "assistant",
                "content": None,
                "reasoning_content": "Done.",
                "tool_calls": [
                    _openai_call(
                        "finalize_review",
                        json.dumps({"result_json": {"ok": 1}}),
                        "call_b",
                    )
                ],
            },
            2,
        ),
    ]
    result = _run_filings("deepseek")
    assert result == {"ok": 1}
    second = provider.requests[1]["body"]
    assert second["thinking"] == {"type": "enabled"}
    assistant = [m for m in second["messages"] if m["role"] == "assistant"]
    assert assistant[0]["reasoning_content"] == "I should search for revenue first."
    assert assistant[0]["tool_calls"][0]["id"] == "call_a"
    first_user = [
        m for m in provider.requests[0]["body"]["messages"] if m["role"] != "system"
    ]
    assert all("reasoning_content" not in m for m in first_user)


def test_reasoning_content_is_kept_on_the_reply(provider):
    from gotham.infrastructure.llm.factory import build_filings_chat_llm

    provider.replies = [
        _openai({"role": "assistant", "content": "x", "reasoning_content": "why"}, 1)
    ]
    reply = build_filings_chat_llm(provider="deepseek").invoke("hi")
    assert reply.reasoning_content == "why"
