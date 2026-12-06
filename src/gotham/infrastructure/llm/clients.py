"""Chat and text clients on the provider SDKs (``openai``, ``ollama``) (C8f).

They replace LangChain's ``ChatOpenAI``, ``ChatOllama`` and ``OllamaLLM`` and
keep what those sent and returned (D-60), pinned by the provider goldens in
``tests/unit/infrastructure/test_provider_requests.py``:

- the same SDK calls with the same arguments, so requests are byte-for-byte
  what the SDKs built for LangChain (headers included);
- replies parsed the same way: tool calls, invalid tool calls and their error
  text (which the model is shown), usage and response metadata;
- provider errors raised under the same class names (``OpenAIRateLimitError``
  ...), which appear in the operator's error text;
- OpenAI-compatible connections get the same TCP keepalive options, unless a
  proxy is configured in the environment.
"""

from __future__ import annotations

import ast
import base64
import functools
import json
import socket
import sys
import urllib.request
from typing import Any, Iterable, Literal, Optional
from urllib.parse import unquote, urlparse
from uuid import uuid4

import httpx2 as httpx  # the httpx the openai SDK uses
import openai
from pydantic import BaseModel

from gotham.harness.models.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from gotham.domain.errors import ContextOverflowError, ProviderError
from gotham.harness.tools.schema import to_openai_tools

# ── errors (same names the operator saw before) ──────────────────────────────
# Each also carries gotham's domain type, added as the LAST base so the OpenAI
# bases and the messages are unchanged (C10, D-62).

_TROUBLESHOOTING = (
    "For troubleshooting, visit: https://docs.langchain.com/oss/python/langchain"
    "/errors/OUTPUT_PARSING_FAILURE "
)


class OutputParserException(ValueError):
    """Tool-call arguments the provider sent could not be parsed."""

    def __init__(self, message: str) -> None:
        super().__init__(f"{message}\n{_TROUBLESHOOTING}")


class OpenAIContextOverflowError(openai.BadRequestError, ContextOverflowError):
    pass


class OpenAIInvalidRequestError(openai.BadRequestError, ProviderError):
    retryable = False


class OpenAIAPIContextOverflowError(openai.APIError, ContextOverflowError):
    pass


class OpenAIAuthenticationError(openai.AuthenticationError, ProviderError):
    retryable = False


class OpenAIPermissionDeniedError(openai.PermissionDeniedError, ProviderError):
    retryable = False


class OpenAIModelNotFoundError(openai.NotFoundError, ProviderError):
    retryable = False


class OpenAIRateLimitError(openai.RateLimitError, ProviderError):
    pass


class OpenAIAPIError(openai.InternalServerError, ProviderError):
    pass


class OpenAITimeoutError(openai.APITimeoutError, ProviderError):
    pass


class OpenAIConnectionError(openai.APIConnectionError, ProviderError):
    pass


def _bad_request(e: openai.BadRequestError) -> Exception:
    overflow = (
        "context_length_exceeded" in str(e)
        or "Input tokens exceed the configured limit" in e.message
        or "prompt is too long" in e.message
        or "ContextWindowExceededError" in e.message
    )
    cls = OpenAIContextOverflowError if overflow else OpenAIInvalidRequestError
    return cls(message=e.message, response=e.response, body=e.body)


def _api_error(e: openai.APIError) -> Exception:
    if "exceeds the context window" in str(e):
        return OpenAIAPIContextOverflowError(
            message=e.message, request=e.request, body=e.body
        )
    status_classes: list[tuple[type, type]] = [
        (openai.AuthenticationError, OpenAIAuthenticationError),
        (openai.PermissionDeniedError, OpenAIPermissionDeniedError),
        (openai.NotFoundError, OpenAIModelNotFoundError),
        (openai.RateLimitError, OpenAIRateLimitError),
        (openai.InternalServerError, OpenAIAPIError),
    ]
    for sdk_cls, our_cls in status_classes:
        if isinstance(e, sdk_cls):
            return our_cls(message=e.message, response=e.response, body=e.body)  # type: ignore[attr-defined]
    if isinstance(e, openai.APITimeoutError):
        return OpenAITimeoutError(e.request)
    if isinstance(e, openai.APIConnectionError):
        return OpenAIConnectionError(message=e.message, request=e.request)
    return e


# ── OpenAI-compatible chat (DeepSeek, Groq) ──────────────────────────────────


def _keepalive_options() -> tuple[tuple[int, int, int], ...]:
    opts: list[tuple[int, int, int]] = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    if sys.platform == "linux":
        opts += [
            (socket.IPPROTO_TCP, 4, 60),  # TCP_KEEPIDLE
            (socket.IPPROTO_TCP, 5, 10),  # TCP_KEEPINTVL
            (socket.IPPROTO_TCP, 6, 3),  # TCP_KEEPCNT
            (socket.IPPROTO_TCP, 18, 120000),  # TCP_USER_TIMEOUT (ms)
        ]
    elif sys.platform == "darwin":
        opts += [
            (socket.IPPROTO_TCP, 16, 60),  # TCP_KEEPALIVE
            (socket.IPPROTO_TCP, 257, 10),  # TCP_KEEPINTVL
            (socket.IPPROTO_TCP, 258, 3),  # TCP_KEEPCNT
        ]
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    except Exception:  # noqa: BLE001 - no probe: keep them all
        return tuple(opts)
    supported = []
    try:
        for level, name, value in opts:
            try:
                probe.setsockopt(level, name, value)
            except OSError:
                continue
            supported.append((level, name, value))
    finally:
        probe.close()
    return tuple(supported)


@functools.cache
def _http_client(base_url: Optional[str], timeout: float) -> Optional[httpx.Client]:
    """One shared connection pool per endpoint, with TCP keepalive."""
    if urllib.request.getproxies():
        return None  # let httpx use the proxy from the environment
    transport = httpx.HTTPTransport(
        socket_options=list(_keepalive_options()),
        limits=httpx.Limits(
            max_connections=1000, max_keepalive_connections=100, keepalive_expiry=5.0
        ),
    )
    return openai.DefaultHttpxClient(
        base_url=base_url or "https://api.openai.com/v1",
        timeout=timeout,
        transport=transport,
    )


def _openai_message(m: Any) -> dict[str, Any]:
    if isinstance(m, ToolMessage):
        return {"content": m.content, "role": "tool", "tool_call_id": m.tool_call_id}
    out: dict[str, Any] = {"content": m.content}
    if isinstance(m, HumanMessage):
        out["role"] = "user"
    elif isinstance(m, SystemMessage):
        out["role"] = "system"
    elif isinstance(m, AIMessage):
        out["role"] = "assistant"
        if m.tool_calls or m.invalid_tool_calls:
            out["tool_calls"] = [
                {
                    "type": "function",
                    "id": c["id"],
                    "function": {
                        "name": c["name"],
                        "arguments": json.dumps(c["args"], ensure_ascii=False),
                    },
                }
                for c in m.tool_calls
            ] + [
                {
                    "type": "function",
                    "id": c["id"],
                    "function": {"name": c["name"], "arguments": c["args"]},
                }
                for c in m.invalid_tool_calls
            ]
            out["content"] = out["content"] or None
            # HAR-17 (D-94): DeepSeek thinking mode needs a tool-calling
            # turn's reasoning back while the loop answers its tool calls.
            if m.reasoning_content:
                out["reasoning_content"] = m.reasoning_content
    else:
        raise TypeError(f"Got unknown type {m}")
    return out


def _as_messages(prompt: Any) -> list[Any]:
    return [HumanMessage(content=prompt)] if isinstance(prompt, str) else list(prompt)


def _parse_openai_tool_call(raw: dict[str, Any]) -> dict[str, Any]:
    arguments = raw["function"]["arguments"]
    if not arguments:
        args = {}
    else:
        try:
            args = json.loads(arguments, strict=False)
        except json.JSONDecodeError as e:
            raise OutputParserException(
                f"Function {raw['function']['name']} arguments:\n\n"
                f"{arguments}\n\nare not valid JSON. "
                f"Received JSONDecodeError {e}"
            ) from e
    return {
        "name": raw["function"]["name"] or "",
        "args": args or {},
        "id": raw.get("id"),
    }


def _openai_usage(usage: dict[str, Any], service_tier: Optional[str]) -> dict:
    input_tokens = usage.get("prompt_tokens") or 0
    output_tokens = usage.get("completion_tokens") or 0
    total = usage.get("total_tokens")
    total = total if total is not None else input_tokens + output_tokens
    tier = service_tier if service_tier in {"priority", "flex"} else None
    prefix = f"{tier}_" if tier else ""
    prompt_details = usage.get("prompt_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or {}
    input_details: dict[str, Any] = {
        "audio": prompt_details.get("audio_tokens"),
        f"{prefix}cache_read": prompt_details.get("cached_tokens"),
        f"{prefix}cache_creation": prompt_details.get("cache_write_tokens"),
    }
    output_details: dict[str, Any] = {
        "audio": completion_details.get("audio_tokens"),
        f"{prefix}reasoning": completion_details.get("reasoning_tokens"),
    }
    if tier is not None:
        input_details[tier] = input_tokens - (
            input_details.get(f"{prefix}cache_read") or 0
        )
        output_details[tier] = output_tokens - (
            output_details.get(f"{prefix}reasoning") or 0
        )
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total,
        "input_token_details": {
            k: v for k, v in input_details.items() if v is not None
        },
        "output_token_details": {
            k: v for k, v in output_details.items() if v is not None
        },
    }


class OpenAIChat:
    """Chat completions on an OpenAI-compatible endpoint; ``invoke() -> AIMessage``."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        base_url: Optional[str],
        timeout: float,
        temperature: float = 0.0,
        max_retries: Optional[int] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> None:
        self.model = model
        self.temperature = temperature
        self.params = dict(
            params or {}
        )  # extra_body, reasoning_effort, response_format
        self.tools: Optional[list[Any]] = None
        client_kwargs: dict[str, Any] = {
            "api_key": api_key,
            "base_url": base_url,
            "timeout": timeout,
            "http_client": _http_client(base_url, timeout),
        }
        if max_retries is not None:
            client_kwargs["max_retries"] = max_retries
        self.client = openai.OpenAI(**client_kwargs)

    def bind_tools(self, tools: Iterable[Any], **_: Any) -> "OpenAIChat":
        bound = object.__new__(OpenAIChat)
        bound.__dict__.update(self.__dict__)
        bound.tools = to_openai_tools(list(tools))
        return bound

    def _payload(self, prompt: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": self.model, "stream": False}
        if "extra_body" in self.params:
            payload["extra_body"] = self.params["extra_body"]
        payload["temperature"] = self.temperature
        for key, value in self.params.items():
            if key != "extra_body":
                payload[key] = value
        if self.tools is not None:
            payload["tools"] = self.tools
        payload["messages"] = [_openai_message(m) for m in _as_messages(prompt)]
        return payload

    def invoke(self, prompt: Any, *_: Any, **__: Any) -> AIMessage:
        payload = self._payload(prompt)
        try:
            if "response_format" in payload:
                payload.pop("stream")
                raw = self.client.chat.completions.with_raw_response.parse(**payload)
            else:
                raw = self.client.chat.completions.with_raw_response.create(**payload)
            response = raw.parse()
        except openai.BadRequestError as e:
            raise _bad_request(e) from e
        except openai.APIError as e:
            mapped = _api_error(e)
            if mapped is e:
                raise
            raise mapped from e
        return self._reply(response)

    def _reply(self, response: Any) -> AIMessage:
        data = response.model_dump(
            exclude={"choices": {"__all__": {"message": {"parsed"}}}}, warnings=False
        )
        if data.get("error"):
            raise ValueError(data.get("error"))
        choice = data["choices"][0]
        message = choice["message"]
        tool_calls, invalid = [], []
        for raw_call in message.get("tool_calls") or []:
            try:
                tool_calls.append(_parse_openai_tool_call(raw_call))
            except Exception as e:  # noqa: BLE001 - becomes an invalid call
                invalid.append(
                    {
                        "name": raw_call["function"]["name"],
                        "args": raw_call["function"]["arguments"],
                        "id": raw_call.get("id"),
                        "error": str(e),
                    }
                )
        usage = data.get("usage")
        service_tier = data.get("service_tier")
        metadata: dict[str, Any] = {"finish_reason": choice.get("finish_reason")}
        if "logprobs" in choice:
            metadata["logprobs"] = choice["logprobs"]
        metadata.update(
            {
                "token_usage": usage,
                "model_provider": "openai",
                "model_name": data.get("model", self.model),
                "system_fingerprint": data.get("system_fingerprint", ""),
            }
        )
        if "id" in data:
            metadata["id"] = data["id"]
        if service_tier:
            metadata["service_tier"] = service_tier
        return AIMessage(
            content=message.get("content", "") or "",
            tool_calls=tool_calls,
            invalid_tool_calls=invalid,
            usage_metadata=_openai_usage(usage, service_tier) if usage else None,
            response_metadata=metadata,
            reasoning_content=message.get("reasoning_content") or None,
        )


# ── Ollama ───────────────────────────────────────────────────────────────────


def _ollama_host(base_url: Optional[str]) -> tuple[Optional[str], dict[str, Any]]:
    """``base_url`` without credentials, and Basic-auth headers if it had any."""
    if not base_url:
        return None, {}
    parsed = urlparse(base_url)
    rebuilt = False
    valid = bool(
        parsed.scheme in {"http", "https"} and parsed.netloc and parsed.hostname
    )
    if not valid and not (parsed.scheme and parsed.netloc) and ":" in base_url:
        with_scheme = urlparse(f"http://{base_url}")
        if with_scheme.netloc and with_scheme.hostname:
            parsed, rebuilt, valid = with_scheme, True, True
    if valid:
        try:
            _ = parsed.port
        except ValueError:
            valid = False
    if not valid:
        return None, {}
    if not parsed.username and not rebuilt:
        return base_url, {}
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    cleaned = f"{parsed.scheme}://{host}{parsed.path}"
    if parsed.query:
        cleaned += f"?{parsed.query}"
    if parsed.fragment:
        cleaned += f"#{parsed.fragment}"
    if not parsed.username:
        return cleaned, {}
    credentials = f"{unquote(parsed.username)}:{unquote(parsed.password or '')}"
    token = base64.b64encode(credentials.encode()).decode()
    return cleaned, {"headers": {"Authorization": f"Basic {token}"}}


def _ollama_client(base_url: Optional[str], client_kwargs: dict[str, Any]) -> Any:
    import ollama

    host, auth = _ollama_host(base_url)
    kwargs = dict(client_kwargs)
    if auth:
        kwargs["headers"] = {**kwargs.get("headers", {}), **auth["headers"]}
    return ollama.Client(host=host, **kwargs)


def _ollama_message(m: Any) -> dict[str, Any]:
    tool_calls = None
    tool_call_id = None
    if isinstance(m, HumanMessage):
        role = "user"
    elif isinstance(m, AIMessage):
        role = "assistant"
        tool_calls = [
            {
                "type": "function",
                "id": c["id"],
                "function": {"name": c["name"], "arguments": c["args"]},
            }
            for c in m.tool_calls
        ] or None
    elif isinstance(m, SystemMessage):
        role = "system"
    elif isinstance(m, ToolMessage):
        role = "tool"
        tool_call_id = m.tool_call_id
    else:
        raise TypeError("Received unsupported message type for Ollama.")
    content = m.content if isinstance(m.content, str) else ""
    if not isinstance(m.content, str):
        for part in m.content:
            if isinstance(part, str):
                content += f"\n{part}"
            elif part.get("type") == "text":
                content += f"\n{part['text']}"
    out: dict[str, Any] = {"role": role, "content": content, "images": []}
    if tool_calls:
        out["tool_calls"] = tool_calls
    if tool_call_id:
        out["tool_call_id"] = tool_call_id
    return out


def _ollama_json(text: str, raw: dict[str, Any], *, skip: bool) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        try:
            return ast.literal_eval(text)
        except (SyntaxError, ValueError) as e:
            if skip:
                return text
            raise OutputParserException(
                f"Function {raw['function']['name']} arguments:\n\n"
                f"{raw['function']['arguments']}"
                "\n\nare not valid JSON or a Python literal. "
                f"Received error: {e}"
            ) from e
    except TypeError as e:
        if skip:
            return text
        raise OutputParserException(
            f"Function {raw['function']['name']} arguments:\n\n"
            f"{raw['function']['arguments']}\n\nare not a string or a "
            f"dictionary. Received TypeError {e}"
        ) from e


def _ollama_args(raw: dict[str, Any]) -> Any:
    if "function" not in raw:
        return None
    name = raw["function"]["name"]
    arguments = raw["function"]["arguments"]
    if not isinstance(arguments, dict):
        return _ollama_json(arguments, raw, skip=False)
    parsed: dict[str, Any] = {}
    for key, value in arguments.items():
        if key == "functionName" and value == name:
            continue
        if isinstance(value, str):
            loaded = _ollama_json(value, raw, skip=True)
            parsed[key] = loaded if isinstance(loaded, (dict, list)) else value
        else:
            parsed[key] = value
    return parsed


class OllamaChat:
    """Ollama ``/api/chat`` (streamed and aggregated); ``invoke() -> AIMessage``."""

    def __init__(
        self,
        *,
        model: str,
        base_url: Optional[str],
        temperature: float = 0.0,
        num_ctx: Optional[int] = None,
        num_predict: Optional[int] = None,
    ) -> None:
        self.model = model
        self.options = {
            k: v
            for k, v in {
                "num_ctx": num_ctx,
                "temperature": temperature,
                "num_predict": num_predict,
            }.items()
            if v is not None
        }
        self.tools: Optional[list[Any]] = None
        self.client = _ollama_client(base_url, {})

    def bind_tools(self, tools: Iterable[Any], **_: Any) -> "OllamaChat":
        bound = object.__new__(OllamaChat)
        bound.__dict__.update(self.__dict__)
        bound.tools = to_openai_tools(list(tools))
        return bound

    def invoke(self, prompt: Any, *_: Any, **__: Any) -> AIMessage:
        params: dict[str, Any] = {
            "messages": [_ollama_message(m) for m in _as_messages(prompt)],
            "stream": True,
            "model": self.model,
            "think": None,
            "format": None,
            "logprobs": None,
            "top_logprobs": None,
            "options": dict(self.options),
            "keep_alive": None,
        }
        if self.tools:
            params["tools"] = self.tools
        content, tool_calls, usage, metadata, got_any = "", [], None, {}, False
        for chunk in self.client.chat(**params):
            text = (
                chunk["message"]["content"]
                if "message" in chunk and "content" in chunk["message"]
                else ""
            )
            if (
                chunk.get("done") is True
                and chunk.get("done_reason") == "load"
                and not text.strip()
            ):
                continue
            got_any = True
            content += text
            if "message" in chunk and (raw_calls := chunk["message"].get("tool_calls")):
                tool_calls += [
                    {
                        "id": str(uuid4()),
                        "name": tc["function"]["name"],
                        "args": _ollama_args(tc) or {},
                    }
                    for tc in raw_calls
                ]
            prompt_count, eval_count = (
                chunk.get("prompt_eval_count"),
                chunk.get("eval_count"),
            )
            if prompt_count is not None and eval_count is not None:
                usage = _add_usage(
                    usage,
                    {
                        "input_tokens": prompt_count,
                        "output_tokens": eval_count,
                        "total_tokens": prompt_count + eval_count,
                    },
                )
            if chunk.get("done") is True:
                metadata = dict(chunk)
                if "model" in metadata:
                    metadata["model_name"] = metadata["model"]
                metadata["model_provider"] = "ollama"
                metadata.pop("message", None)
        if not got_any:
            raise ValueError("No data received from Ollama stream.")
        return AIMessage(
            content=content,
            tool_calls=tool_calls,
            usage_metadata=usage,
            response_metadata=metadata,
        )


def _add_usage(total: Optional[dict], more: dict) -> dict:
    if total is None:
        return more
    return {k: total[k] + more[k] for k in more}


class _OllamaTextFormat(BaseModel):
    format: Literal["", "json"] = ""


class OllamaText:
    """Ollama ``/api/generate`` (streamed and aggregated); ``invoke(str) -> str``."""

    def __init__(
        self,
        *,
        model: str,
        base_url: Optional[str],
        temperature: float = 0.0,
        num_ctx: Optional[int] = None,
        format: Any = "",
        timeout: Optional[float] = None,
        num_predict: Optional[int] = None,
    ) -> None:
        self.model = model
        self.temperature = temperature
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        # Only '' or 'json' (a JSON schema is rejected: KB-29, as before).
        self.format = _OllamaTextFormat(format=format).format
        self.client = _ollama_client(
            base_url, {"timeout": timeout} if timeout is not None else {}
        )

    def invoke(self, prompt: str, *_: Any, **__: Any) -> str:
        from ollama import Options

        stream = self.client.generate(
            prompt=prompt,
            stream=True,
            model=self.model,
            think=None,
            format=self.format,
            options=Options(
                num_ctx=self.num_ctx,
                temperature=self.temperature,
                num_predict=self.num_predict,
            ),
            keep_alive=None,
        )
        text, got_any = "", False
        for chunk in stream:
            got_any = True
            text += chunk.get("response", "")
        if not got_any:
            raise ValueError("No data received from Ollama stream.")
        return text


__all__ = [
    "OllamaChat",
    "OllamaText",
    "OpenAIChat",
    "OutputParserException",
]
