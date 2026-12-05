"""The agent loop on Google ADK (Stage 4, C7).

``run_loop`` runs one agent as an ADK ``LlmAgent`` under a ``Runner``: ADK
drives model -> tools -> model; a ``LoopPolicy`` makes every decision.

- The model is ``_TranscriptModel``, an ADK ``BaseLlm`` over the existing
  LangChain chat model. It keeps the exact LangChain transcript the legacy
  loops sent (ADK drops empty replies and rewrites ids in its own history),
  so provider requests are byte-identical. C8 replaces it with the native
  ADK providers when LangChain goes.
- Every tool call, including unknown names and the provider's invalid calls,
  goes through ``LoopPolicy.run_tool_call`` / ``invalid_call_reply``.
- ``before_model_callback`` closes a tool step, enforces the step cap and
  sends exactly the agent's system prompt.
- ADK's event loop runs on a helper thread and only orchestrates. Every piece
  of gotham code (model call, tools, policy decisions, progress hooks) is
  handed back to the caller's thread and runs there, as in the legacy loops:
  progress hooks are thread-local, and the caller's thread may already have
  an asyncio loop marked running (Playwright's sync API leaves one), where
  ``asyncio.run`` is refused and sync Playwright calls would fail.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import queue
import threading
from typing import Any, AsyncGenerator, Optional

from google.adk.agents import LlmAgent
from google.adk.agents.run_config import RunConfig
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.base_tool import BaseTool
from google.genai import types
from langchain_core.messages import ToolMessage

from gotham.harness.context.assembly import (
    adk_instruction,
    initial_messages,
    set_system_instruction,
    user_message,
)
from gotham.harness.loop.policies import LoopPolicy, LoopState

_APP = "gotham"
_USER = "gotham"
_INVALID_CALL = "_gotham_invalid_tool_call"


class _CallerThread:
    """Runs functions on the thread that called ``run_loop``.

    The ADK side awaits ``call``; the caller's thread sits in ``serve`` and
    runs each function as it arrives, until ``close``.
    """

    def __init__(self) -> None:
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._abandoned = False

    async def call(self, fn: Any, *args: Any) -> Any:
        if self._abandoned:
            raise asyncio.CancelledError("the caller's thread stopped serving")
        future: concurrent.futures.Future = concurrent.futures.Future()
        self._queue.put((fn, args, future))
        return await asyncio.wrap_future(future)

    def abandon(self) -> None:
        """The caller's thread was interrupted: fail everything still queued."""
        self._abandoned = True
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return
            if item is not None:
                item[2].cancel()

    def close(self) -> None:
        self._queue.put(None)

    def serve(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            fn, args, future = item
            try:
                future.set_result(fn(*args))
            except BaseException as exc:  # noqa: BLE001 — re-raised on the ADK side
                future.set_exception(exc)


class _Run:
    """One loop run: policy, state and the id mapping between both worlds."""

    def __init__(
        self, policy: LoopPolicy, state: LoopState, bound_llm: Any, system_prompt: str
    ):
        self.policy = policy
        self.state = state
        self.bound_llm = bound_llm
        self.system_prompt = system_prompt
        self.calls: dict[str, tuple[str, dict]] = {}  # adk id -> (kind, call)
        self.consumed = (
            1  # ADK contents already in the transcript (the first user turn)
        )
        self.closing_tool_step = False
        self.stopped = False
        self.text_reply: Any = None
        self.caller = _CallerThread()

    # ── model side ───────────────────────────────────────────────────────
    def absorb(self, contents: list[types.Content]) -> None:
        """Append what ADK added since the last model call to the transcript."""
        new = contents[self.consumed :]
        self.consumed = len(contents)
        if new and new[0].role == "model":
            new = new[1:]  # our own previous reply (absent when it was empty)
        for content in new:
            for part in content.parts or []:
                if part.function_response is not None:
                    kind_call = self.calls[part.function_response.id or ""]
                    original_id = _original_id(kind_call)
                    reply = (part.function_response.response or {}).get("result", "")
                    self.state.transcript.append(
                        ToolMessage(content=reply, tool_call_id=original_id)
                    )
                elif part.text is not None and content.role == "user":
                    self.state.transcript.append(user_message(part.text))

    def reply(self, response: Any) -> types.Content:
        """ADK content for the model reply; remembers each call by a unique id."""
        policy, step = self.policy, self.state.step
        parts: list[types.Part] = []
        content = getattr(response, "content", "")
        valid = policy.order_tool_calls(getattr(response, "tool_calls", None) or [])
        invalid = policy.invalid_tool_calls(response)
        for k, call in enumerate(valid):
            adk_id = f"gotham-{step}-{k}"
            self.calls[adk_id] = ("tool", call)
            args = call.get("args")
            parts.append(
                types.Part(
                    function_call=types.FunctionCall(
                        id=adk_id,
                        name=call.get("name", ""),
                        args=args if isinstance(args, dict) else {},
                    )
                )
            )
        for k, call in enumerate(invalid):
            adk_id = f"gotham-{step}-invalid-{k}"
            self.calls[adk_id] = ("invalid", call)
            parts.append(
                types.Part(
                    function_call=types.FunctionCall(
                        id=adk_id, name=_INVALID_CALL, args={}
                    )
                )
            )
        if parts:
            self.closing_tool_step = True
        else:
            self.text_reply = response
        if isinstance(content, str) and content:
            parts.insert(0, types.Part(text=content))
        return types.Content(role="model", parts=parts)

    def model_step(self, contents: list[types.Content]) -> LlmResponse:
        """One model call, on the caller's thread."""
        state = self.state
        self.absorb(contents)
        state.step += 1
        state.transcript = self.policy.prepare_messages(state, state.transcript)
        response = self.policy.call_model(state, self.bound_llm, state.transcript)
        state.transcript.append(response)
        return LlmResponse(
            content=self.reply(response), usage_metadata=_usage(response)
        )

    def after_invocation(self) -> Optional[str]:
        """An ADK invocation ended: the next user message, or None to stop."""
        state = self.state
        if self.stopped or state.final_result is not None or self.text_reply is None:
            return None
        nudge = self.policy.on_text_reply(state, self.text_reply)
        if nudge is None:
            return None
        if state.step >= state.max_steps:
            self.policy.on_step_cap(state)
            return None
        self.text_reply = None
        return nudge

    # ── tool side ────────────────────────────────────────────────────────
    def run_call(self, adk_id: str) -> str:
        kind, call = self.calls[adk_id]
        if self.policy.stop_after_finalize and self.state.final_result is not None:
            return ""  # the legacy loop stopped reading the turn here
        if kind == "invalid":
            return self.policy.invalid_call_reply(self.state, call)
        return self.policy.run_tool_call(self.state, call)

    # ── callbacks ────────────────────────────────────────────────────────
    async def before_model(
        self, callback_context: Any, llm_request: LlmRequest
    ) -> Optional[LlmResponse]:
        set_system_instruction(llm_request, self.system_prompt)
        return await self.caller.call(self._close_step)

    def _close_step(self) -> Optional[LlmResponse]:
        state = self.state
        if self.closing_tool_step:
            self.closing_tool_step = False
            if state.final_result is not None or self.policy.end_tool_step(state):
                return self._stop()
        if state.step >= state.max_steps:
            self.policy.on_step_cap(state)
            return self._stop()
        return None

    async def on_tool_error(
        self, tool: Any, args: dict, tool_context: Any, error: Exception
    ) -> Optional[dict]:
        if (
            isinstance(tool, _LoopTool)
            or tool_context.function_call_id not in self.calls
        ):
            return None  # a real error inside a tool or callback: let it propagate
        content = await self.caller.call(self.run_call, tool_context.function_call_id)
        if self.state.final_result is not None:
            tool_context.actions.skip_summarization = True
        return {"result": content}

    def _stop(self) -> LlmResponse:
        self.stopped = True
        return LlmResponse(content=types.Content(role="model", parts=[]))


def _original_id(kind_call: tuple[str, dict]) -> Any:
    kind, call = kind_call
    if kind == "invalid":
        return call.get("id") or ""
    return call.get("id", "")


def _usage(response: Any) -> Optional[types.GenerateContentResponseUsageMetadata]:
    """The provider's token counts, as LangChain reported them (None if absent)."""
    usage = getattr(response, "usage_metadata", None)
    if not usage:
        return None
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=usage.get("input_tokens"),
        candidates_token_count=usage.get("output_tokens"),
        total_token_count=usage.get("total_tokens"),
    )


class _NoUsageWarning(logging.Filter):
    """Drop ADK's per-call warning for replies without token counts.

    The legacy loops logged nothing for these; providers that report no usage
    (and the scripted test model) would otherwise warn on every step.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return not str(record.msg).startswith("Skipping missing token usage metadata")


_ADK_METRICS_LOGGER = logging.getLogger("google_adk.google.adk.telemetry._metrics")
if not any(isinstance(f, _NoUsageWarning) for f in _ADK_METRICS_LOGGER.filters):
    _ADK_METRICS_LOGGER.addFilter(_NoUsageWarning())


class _TranscriptModel(BaseLlm):
    """ADK model over a LangChain chat model, keeping the exact transcript."""

    model_config = {"arbitrary_types_allowed": True}
    run: Any = None

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        run: _Run = self.run
        yield await run.caller.call(run.model_step, llm_request.contents)


class _LoopTool(BaseTool):
    """One agent tool as seen by ADK; the policy runs it."""

    def __init__(self, tool: Any, run: _Run):
        super().__init__(name=tool.name, description=tool.description or "")
        self._run = run

    def _get_declaration(self) -> types.FunctionDeclaration:
        return types.FunctionDeclaration(name=self.name, description=self.description)

    async def run_async(self, *, args: dict[str, Any], tool_context: Any) -> Any:
        content = await self._run.caller.call(
            self._run.run_call, tool_context.function_call_id
        )
        if self._run.state.final_result is not None:
            tool_context.actions.skip_summarization = True
        return {"result": content}


def run_loop(
    policy: LoopPolicy,
    *,
    system_prompt: str,
    initial_message: str,
    tools: list[Any],
    chat_llm: Any,
    max_steps: int,
) -> Optional[dict[str, Any]]:
    """Run one agent to completion on ADK; return the policy's result."""
    all_tools = list(tools) + [policy.finalize_tool()]
    bound = policy.bind_tools(chat_llm, all_tools)
    state = LoopState(
        max_steps=max_steps,
        transcript=initial_messages(system_prompt, initial_message),
    )
    run = _Run(policy, state, bound, system_prompt)
    agent = LlmAgent(
        name="gotham_agent",
        model=_TranscriptModel(model="gotham-transcript", run=run),
        tools=[_LoopTool(t, run) for t in all_tools],
        before_model_callback=run.before_model,
        on_tool_error_callback=run.on_tool_error,
        **adk_instruction(system_prompt),
    )
    sessions = InMemorySessionService()
    runner = Runner(app_name=_APP, agent=agent, session_service=sessions)
    # every model call counts; one extra for the call the step cap refuses
    run_config = RunConfig(max_llm_calls=max_steps + 1)

    async def drive() -> None:
        session = await sessions.create_session(app_name=_APP, user_id=_USER)
        message: Optional[str] = initial_message
        while message is not None:
            async for _event in runner.run_async(
                user_id=_USER,
                session_id=session.id,
                new_message=types.Content(
                    role="user", parts=[types.Part(text=message)]
                ),
                run_config=run_config,
            ):
                pass
            message = await run.caller.call(run.after_invocation)

    outcome: dict[str, BaseException] = {}

    def adk_thread() -> None:
        try:
            asyncio.run(drive())
        except BaseException as exc:  # noqa: BLE001 — re-raised on the caller's thread
            outcome["error"] = exc
        finally:
            run.caller.close()

    helper = threading.Thread(target=adk_thread, name="gotham-adk", daemon=True)
    helper.start()
    try:
        run.caller.serve()
    except BaseException:
        # e.g. Ctrl-C while waiting: let the ADK thread unwind, then re-raise
        run.caller.abandon()
        raise
    helper.join()
    if "error" in outcome:
        raise outcome["error"]
    return policy.finish(state)
