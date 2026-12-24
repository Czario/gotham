"""The filings agent loop: entry point and policy (runs on ADK since C7).

``run_agent_loop`` resolves the step and retry limits and the chat model,
then runs the agent on the ADK engine (``harness/loop/agent.py``) with
``FilingsLoopPolicy``, which makes this loop's decisions:

    system prompt → model with bound tools → execute tool calls (finalize
    last) → feed results back → … → terminal finalize tool.

Repeated identical calls and hierarchy tools past the retry limit count as
non-resolving; ``max_retries`` consecutive non-resolving steps end the run.
The step cap is ``max_steps`` (default ``AGENT_MAX_STEPS``).
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Collection, Iterator

from gotham.harness.tools.schema import JsonObject
from gotham.domain.errors import (
    AgentContextOverflowError,
    AgentProviderError,
    ConfigError,
    ContextOverflowError,
    is_retryable,
)
from gotham.harness.models.messages import AIMessage

from gotham.harness.context.budget import agent_context_tokens
from gotham.harness.tracing.hooks import report_call, report_detail
from gotham.harness.tracing.redaction import redact
from gotham.harness.context.untrusted import (
    frame_untrusted,
    is_untrusted_tool,
    with_untrusted_rule,
)
from gotham.harness.tools.caps import cap_tool_result
from gotham.harness.tools.permissions import ToolPermission
from gotham.harness.tools.registry import ToolRegistry
from gotham.harness.loop.agent import run_loop
from gotham.harness.loop.policies import (
    DEFAULT_FINALIZE_DESCRIPTION,
    LoopPolicy,
    LoopState,
)
from gotham.harness.loop.model import LoopSettings, loop_model
from gotham.harness.models.llm_json import parse_llm_json

logger = logging.getLogger(__name__)


def _settings() -> LoopSettings:
    return loop_model("filings").settings


def build_chat_llm(**kwargs: Any) -> Any:
    """The filings chat model, from the installed loop model (D-140)."""
    return loop_model("filings").build_chat_llm(**kwargs)


# Per-tool result caps.  Document-navigation tools (used by the guidance pass)
# get larger caps so one call can return a whole MD&A section.
_TOOL_RESULT_CAPS: dict[str, int] = {
    "read_lines": 60_000,
    "search": 16_000,
    "grep": 16_000,
    # Hierarchy tools return the FULL tree; truncating mid-tree corrupts the
    # agent's context, so these get the same generous cap as document reads.
    "query_stored_hierarchy": 60_000,
    "query_filing_hierarchy": 60_000,
    "query_hierarchy_diff": 60_000,
    "query_sec_presentation_tree": 60_000,
    "query_historical_gaps": 60_000,
    "preview_hierarchy": 60_000,
    "lint_hierarchy": 16_000,
}


class _NetworkDiagnosticHandler(logging.Handler):
    """Intercepts transient HTTP/API connection retries and surfaces them to terminal."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if "Retrying request in" in msg:
                report_call(f"  [network]  ⚠ API connection issue, {msg.lower()}")
                report_detail("⚠ retrying API connection...")
            elif "timed out" in msg.lower() or "connecttimeout" in msg.lower():
                report_call(f"  [network]  ⚠ connection delay/timeout: {msg[:100]}")
                report_detail("⚠ connection timeout...")
        except Exception:
            pass


def _summarize_tool_result(tool_name: str, result: Any, dur: float) -> str:
    """Generate a clean, single-line semantic summary of a tool execution."""
    dur_str = f"{dur:.2f}s" if dur < 1.0 else f"{dur:.1f}s"
    if isinstance(result, str):
        if result.startswith(("Tool error:", "Error:", "Invalid JSON")):
            return f"✗ {result[:100]} ({dur_str})"
        if tool_name == "query_hierarchy_diff":
            first_line = result.strip().split("\n")[0]
            if first_line.startswith("SUMMARY:"):
                clean = first_line.replace("SUMMARY:", "").strip()
                return f"✓ query_hierarchy_diff in {dur_str} — {clean}"
            return f"✓ query_hierarchy_diff in {dur_str}"
        if tool_name == "query_filing_hierarchy":
            lines = [l for l in result.strip().split("\n") if l.strip()]
            return f"✓ query_filing_hierarchy in {dur_str} ({len(lines)} lines)"
        if tool_name == "query_stored_hierarchy":
            lines = [l for l in result.strip().split("\n") if l.strip()]
            return f"✓ query_stored_hierarchy in {dur_str} ({len(lines)} lines)"
        if tool_name == "preview_hierarchy":
            ok = "no duplicate paths" in result
            status = "✓ clean" if ok else "⚠ check failures"
            return f"✓ preview_hierarchy in {dur_str} — {status}"
        if tool_name == "decide_mapping":
            first_line = result.strip().split("\n")[0]
            return f"✓ decide_mapping in {dur_str} — {first_line}"
        if tool_name == "propose_hierarchy":
            first_line = result.strip().split("\n")[0]
            lint_msg = ""
            if "Linter passed" in result:
                lint_msg = ", linter passed"
            elif "Linter found" in result:
                lint_msg = ", linter warnings found"
            return f"✓ propose_hierarchy in {dur_str} — {first_line}{lint_msg}"
        if tool_name == "lint_hierarchy":
            first_line = result.strip().split("\n")[0]
            return f"✓ lint_hierarchy in {dur_str} — {first_line}"
    return f"✓ {tool_name} in {dur_str}"


def _emit(on_event: Callable[[dict], None] | None, record: dict) -> None:
    """Fire a structured event; auditing must never break the loop."""
    if on_event is None:
        return
    try:
        on_event(record)
    except Exception:  # noqa: BLE001
        logger.debug("agent event handler failed", exc_info=True)


def parse_json_object(raw: str) -> dict[str, Any] | None:
    """Strip markdown fences and parse a JSON object; ``None`` on failure.

    Tolerant of leading/trailing prose around the object (common with smaller
    models) — it slices from the first ``{`` to the last ``}``.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = parse_llm_json(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _build_finalize_tool(name: str, description: str | None):
    """Create the terminal tool the agent must call with its JSON result."""
    from gotham.harness.tools.schema import tool as _as_tool

    @_as_tool
    def finalize_tool(result_json: JsonObject) -> str:
        """Call this when done. Pass all results as one JSON object."""
        return json.dumps(result_json)

    finalize_tool.name = name
    finalize_tool.description = description  # None for the stock audit
    return finalize_tool


def _is_non_resolving_tool_result(tool_name: str, result: Any) -> bool:
    """Return True if a tool call failed or reported unresolved critic/linter issues."""
    if not isinstance(result, str):
        return False
    text = result.strip()
    if text.startswith(
        ("Tool error:", "Unknown tool:", "Invalid JSON", "Error:", "Warning:")
    ):
        return True
    if (
        tool_name in ("propose_hierarchy", "lint_hierarchy", "check_hierarchy")
        and "FINDINGS:" in text
    ):
        return True
    if tool_name == "preview_hierarchy" and "CHECK FAILURES" in text:
        return True
    if tool_name == "check_signs" and "sign violation(s) remaining" in text:
        return True
    if tool_name == "search" and text.startswith("No lines found"):
        return True
    if tool_name == "read_lines" and text.startswith("Invalid range"):
        return True
    if tool_name == "query_statement_rows" and text.startswith("No numeric rows"):
        return True
    return False


def require_configured_model() -> None:
    """Raise ``ValueError`` unless the filings provider and model name are set.

    The stock audit's review was skipped in that case (its old ``ADKLlmAgent``
    resolved the model name on construction, even with a chat model passed
    in); it calls this to keep doing so.
    """
    require = loop_model("filings").require_model
    if require is not None:
        require()


def run_agent_loop(
    system_prompt: str,
    initial_message: str,
    tools: list,
    *,
    ticker: str = "?",
    max_steps: int | None = None,
    max_retries: int | None = None,
    finalize_name: str = "finalize_review",
    finalize_description: str | None = DEFAULT_FINALIZE_DESCRIPTION,
    parse_final_result: Callable[[str], dict[str, Any] | None] | None = None,
    recovery_regex: re.Pattern | None = None,
    chat_llm: Any = None,
    on_event: Callable[[dict], None] | None = None,
    before_tool_callback: Callable[[str, dict[str, Any]], Any] | None = None,
    after_tool_callback: Callable[[str, dict[str, Any], Any], Any] | None = None,
    finalize_validator: Callable[[dict[str, Any]], str | None] | None = None,
    role: str | None = None,
    granted_permissions: Collection[ToolPermission] | None = None,
    task_label: str | None = None,
    warn_before_cap: bool = False,
) -> dict[str, Any] | None:
    """Run the tool-calling agent loop.

    *task_label* names this run in "still waiting" lines (e.g. "income
    hierarchy" when several statements run at once); it defaults to *role*.

    Args:
        system_prompt: Full system prompt.
        initial_message: First human message.
        tools: LangChain tools; the terminal finalize tool is appended.
        ticker: For logging / progress.
        max_steps: Optional hard step cap (defaults to the profile's ``AGENT_MAX_STEPS``).
        max_retries: Max consecutive non-resolving turns before exiting (capped at 3).
        finalize_name: Name of the terminal tool.
        finalize_description: Docstring for the terminal tool.
        parse_final_result: Parser for the terminal tool's JSON result (sent as text).
            Defaults to :func:`parse_json_object`.
        recovery_regex: Pattern used to recover a final JSON blob from the last
            AI message when the agent never called the terminal tool.
        chat_llm: Pre-built tool-calling chat model (tests / dependency
            injection).  When ``None``, ``build_chat_llm()`` is used.
        warn_before_cap: Tell the model, before its second-to-last step, to
            call the terminal tool now.
        on_event: Optional structured event sink.  Receives dicts such as
            ``{"event": "tool_call", "step": n, "tool": name, "args": {...}}``
            — used by the audit trail (P7).

    Returns:
        The parsed final result dict, or ``None`` if the agent produced none.
    """
    config = _settings()
    if parse_final_result is None:
        parse_final_result = parse_json_object
    if recovery_regex is None:
        recovery_regex = re.compile(r"\{.*\}", re.DOTALL)

    effective_max_steps = (
        max(1, int(max_steps))
        if max_steps is not None
        else max(1, int(getattr(config, "AGENT_MAX_STEPS", 8)))
    )
    configured_max_retries = (
        int(max_retries)
        if max_retries is not None
        else int(getattr(config, "AGENT_MAX_RETRIES", 3))
    )
    effective_max_retries = min(3, max(1, configured_max_retries))

    if chat_llm is None:
        try:
            chat_llm = build_chat_llm(role=role)
        except ValueError as exc:
            # HAR-16 (D-93): fail loudly; "no result" hid a missing/unsupported model
            raise ConfigError(f"agent loop unavailable for {ticker}: {exc}") from exc

    return _run_on_adk(
        FilingsLoopPolicy(
            ticker=ticker,
            max_retries=effective_max_retries,
            finalize_name=finalize_name,
            finalize_description=finalize_description,
            parse_final_result=parse_final_result,
            recovery_regex=recovery_regex,
            on_event=on_event,
            before_tool_callback=before_tool_callback,
            after_tool_callback=after_tool_callback,
            finalize_validator=finalize_validator,
            granted_permissions=granted_permissions,
            task_label=task_label or role or finalize_name,
            warn_before_cap=warn_before_cap,
        ),
        system_prompt=with_untrusted_rule(system_prompt, tools),  # SEC-1a
        initial_message=initial_message,
        tools=tools,
        chat_llm=chat_llm,
        max_steps=effective_max_steps,
        context_tokens=agent_context_tokens(
            config.LLM_PROVIDER,
            config.LLM_CONTEXT_TOKENS,
            config.OLLAMA_NUM_CTX,
            output_reserve=config.LLM_MAX_OUTPUT_TOKENS,
        ),
    )


# ── the loop's policy on the ADK engine (Stage 4, C7) ───────────────────────


_WATCHED_LOGGERS = ("openai._base_client", "openai", "httpx")
# CONC-2 (D-104): one handler for all running loops, attached while any loop
# runs. A handler per loop reported every retry line once per running loop;
# now each record is reported once, to the hooks of the context that logged it.
_DIAG_HANDLER = _NetworkDiagnosticHandler()
_DIAG_LOCK = threading.Lock()
_diag_users = 0


@contextmanager
def _network_diagnostics() -> Iterator[None]:
    global _diag_users
    with _DIAG_LOCK:
        if _diag_users == 0:
            for name in _WATCHED_LOGGERS:
                logging.getLogger(name).addHandler(_DIAG_HANDLER)
        _diag_users += 1
    try:
        yield
    finally:
        with _DIAG_LOCK:
            _diag_users -= 1
            if _diag_users == 0:
                for name in _WATCHED_LOGGERS:
                    logging.getLogger(name).removeHandler(_DIAG_HANDLER)


def _run_on_adk(policy: "FilingsLoopPolicy", **kwargs: Any) -> dict[str, Any] | None:
    with _network_diagnostics():
        return run_loop(policy, **kwargs)


class FilingsLoopPolicy(LoopPolicy):
    """The filings loop's decisions, step for step as the legacy loop made them."""

    stop_after_finalize = True

    def __init__(
        self,
        *,
        ticker: str,
        max_retries: int,
        finalize_name: str,
        finalize_description: str | None,
        parse_final_result: Callable[[str], dict[str, Any] | None],
        recovery_regex: re.Pattern,
        on_event: Callable[[dict], None] | None,
        before_tool_callback: Callable[[str, dict[str, Any]], Any] | None,
        after_tool_callback: Callable[[str, dict[str, Any], Any], Any] | None,
        finalize_validator: Callable[[dict[str, Any]], str | None] | None,
        granted_permissions: Collection[ToolPermission] | None = None,
        task_label: str = "agent",
        warn_before_cap: bool = False,
    ) -> None:
        self.warn_before_cap = warn_before_cap
        self.granted_permissions = granted_permissions  # SEC-6a
        self.task_label = task_label
        self.ticker = ticker
        self.max_retries = max_retries
        self.finalize_name = finalize_name
        self.finalize_description = finalize_description
        self.parse_final_result = parse_final_result
        self.recovery_regex = recovery_regex
        self.on_event = on_event
        self.before_tool_callback = before_tool_callback
        self.after_tool_callback = after_tool_callback
        self.finalize_validator = finalize_validator
        self.registry: ToolRegistry | None = None
        self.consecutive_non_resolving = 0
        self.seen_tool_calls: dict[str, int] = {}
        self.tool_name_counts: dict[str, int] = {}
        self.step_had_non_resolving = False
        self.elapsed = 0.0

    def finalize_tool(self) -> Any:
        return _build_finalize_tool(self.finalize_name, self.finalize_description)

    @contextmanager
    def _waiting_log(self, step: int, provider: str) -> Iterator[None]:
        """Say so every few seconds while one LLM call is still open.

        A stalled request used to leave no line at all for minutes (D-165).
        """
        every = float(getattr(_settings(), "LLM_WAIT_LOG_SECONDS", 30.0) or 0)
        if every <= 0:
            yield
            return
        done = threading.Event()

        def _watch() -> None:
            waited = 0.0
            while not done.wait(every):
                waited += every
                logger.warning(
                    "Agent step %d for %s (%s): still waiting on %s after %.0fs",
                    step,
                    self.ticker,
                    self.task_label,
                    provider,
                    waited,
                )
                report_call(
                    f"  [wait]  {self.ticker} {self.task_label}: "
                    f"still waiting on {provider} ({waited:.0f}s)"
                )

        # The output callbacks are context-local: run the watcher in ours.
        ctx = contextvars.copy_context()
        watcher = threading.Thread(
            target=ctx.run, args=(_watch,), name="llm-wait-log", daemon=True
        )
        watcher.start()
        try:
            yield
        finally:
            done.set()

    def bind_tools(self, chat_llm: Any, all_tools: list[Any]) -> Any:
        bound = chat_llm.bind_tools(all_tools)
        self.registry = ToolRegistry(all_tools, self.granted_permissions)
        return bound

    def step_warning(self, state: LoopState) -> str | None:
        if not self.warn_before_cap or state.step != max(1, state.max_steps - 1):
            return None
        left = state.max_steps - state.step + 1
        return (
            f"Step limit: {left} model call(s) left, including this one. Stop "
            f"searching and call {self.finalize_name} now with everything you have "
            "found (an empty list if there is nothing). A run that ends without "
            f"{self.finalize_name} saves nothing."
        )

    def call_model(self, state: LoopState, bound_llm: Any, messages: list[Any]) -> Any:
        step = state.step
        self.step_had_non_resolving = False
        provider = _settings().LLM_PROVIDER
        provider_str = provider or "llm"
        report_detail(f"calling {provider_str}...")
        _emit(self.on_event, {"event": "llm_step", "step": step, "provider": provider})
        try:
            _t0 = time.perf_counter()
            with self._waiting_log(step, provider_str):
                response = bound_llm.invoke(messages)
            self.elapsed = time.perf_counter() - _t0
        except Exception as exc:
            # Preserve the provider's exact status/body for the operator.
            # SEC-5 (D-100): provider errors can echo keys; mask before the
            # detail is logged, published or raised.
            detail = redact(f"{type(exc).__name__}: {exc}")
            logger.error(
                "Agent LLM call failed for %s — %s",
                self.ticker,
                detail,
                exc_info=True,
            )
            report_call(f"    ✗ {provider_str} error: {detail[:300]}")
            _emit(
                self.on_event,
                {"event": "provider_error", "step": step, "detail": detail[:800]},
            )
            if isinstance(exc, ContextOverflowError):
                raise AgentContextOverflowError(
                    f"LLM context window exceeded at agent call: {detail}"
                ) from exc
            raise AgentProviderError(
                f"LLM provider failed at agent call: {detail}",
                retryable=is_retryable(exc),
            ) from exc
        return response

    def order_tool_calls(self, tool_calls: list[dict]) -> list[dict]:
        # Always execute action/inspection tools BEFORE the terminal finalize tool
        # when the model emits multiple tool calls in a single turn.
        return sorted(
            tool_calls,
            key=lambda tc: 1 if tc.get("name", "") == self.finalize_name else 0,
        )

    def _frame(self, tool_name: str, result: Any) -> str:
        """SEC-1a (D-97): document text goes back framed as untrusted data."""
        text = str(result)
        tool = self.registry.get(tool_name) if self.registry is not None else None
        if (
            tool is None
            or not is_untrusted_tool(tool)
            or text.startswith(("Tool error", "Unknown tool"))
        ):
            return text
        return frame_untrusted(text, source=tool_name)

    def invalid_tool_calls(self, response: Any) -> list[dict]:
        """Calls whose arguments the provider could not parse.

        They stay in the model's message, so each must get a reply: DeepSeek
        and OpenAI reject the next request when any tool call has none.
        """
        return list(getattr(response, "invalid_tool_calls", None) or [])

    def invalid_call_reply(self, state: LoopState, call: dict) -> str:
        err = call.get("error") or "Invalid tool call arguments"
        tool_name = call.get("name") or "unknown"
        self.step_had_non_resolving = True
        logger.warning(
            "Agent step %d for %s → invalid tool call: %s: %s",
            state.step,
            self.ticker,
            tool_name,
            err,
        )
        report_call(f"  [tool]  ✗ invalid call to {tool_name}: {str(err)[:100]}")
        return (
            f"Error: Invalid arguments for tool {tool_name}: {err}. "
            "Send the arguments as valid JSON and call the tool again."
        )

    def run_tool_call(self, state: LoopState, call: dict) -> str:
        step, ticker, finalize_name = state.step, self.ticker, self.finalize_name
        tool_name = call.get("name", "")
        tool_args = call.get("args", {})

        call_sig = f"{tool_name}:{json.dumps(tool_args, sort_keys=True, default=str)}"
        self.seen_tool_calls[call_sig] = self.seen_tool_calls.get(call_sig, 0) + 1
        if self.seen_tool_calls[call_sig] > 1:
            self.step_had_non_resolving = True
        if tool_name in (
            "propose_hierarchy",
            "preview_hierarchy",
            "check_hierarchy",
            "lint_hierarchy",
            "check_signs",
        ):
            self.tool_name_counts[tool_name] = (
                self.tool_name_counts.get(tool_name, 0) + 1
            )
            if self.tool_name_counts[tool_name] > self.max_retries:
                self.step_had_non_resolving = True

        logger.info(
            "Agent call for %s → tool: %s(%s)",
            ticker,
            tool_name,
            str(tool_args)[:120],
        )
        if tool_name == finalize_name:
            report_detail("finalizing...")
        else:
            report_detail(f"tool: {tool_name}")
        _emit(
            self.on_event,
            {"event": "tool_call", "step": step, "tool": tool_name, "args": tool_args},
        )

        if tool_name == finalize_name:
            return self._finalize(state, tool_args)

        if callable(self.before_tool_callback):
            cb_override = self.before_tool_callback(tool_name, tool_args)
            if cb_override is not None:
                return str(cb_override)

        assert self.registry is not None
        result, _tool_dur = self.registry.invoke(tool_name, tool_args)

        if callable(self.after_tool_callback):
            post_res = self.after_tool_callback(tool_name, tool_args, result)
            if post_res is not None:
                result = post_res

        if _is_non_resolving_tool_result(tool_name, result):
            self.step_had_non_resolving = True

        tool_summary = _summarize_tool_result(tool_name, result, _tool_dur)
        logger.info(
            "Agent tool result for %s → %s (%.1fs)",
            ticker,
            tool_summary,
            self.elapsed,
        )

        result = cap_tool_result(tool_name, result, _TOOL_RESULT_CAPS)
        return self._frame(tool_name, result)

    def _finalize(self, state: LoopState, tool_args: dict) -> str:
        ticker, finalize_name = self.ticker, self.finalize_name
        raw_result = tool_args.get("result_json", "")
        result_str = (
            raw_result if isinstance(raw_result, str) else json.dumps(raw_result)
        )
        logger.info("Agent finalize JSON for %s: %s", ticker, result_str[:1000])

        parsed = self.parse_final_result(result_str)
        if parsed is None:
            self.step_had_non_resolving = True
            report_call(f"  [tool]  ✗ {finalize_name} — could not parse result JSON")
            return "Failed to parse result JSON. Ensure it is a valid JSON object."
        validation_err = (
            self.finalize_validator(parsed)
            if callable(self.finalize_validator)
            else None
        )
        if validation_err:
            self.step_had_non_resolving = True
            report_call(
                f"  [tool]  ⚠ {finalize_name} rejected by verifier: {validation_err[:120]}"
            )
            return f"Cannot finalize yet: {validation_err}"
        state.final_result = parsed
        logger.info(
            "Agent finalize for %s: %d key(s)",
            ticker,
            len(parsed),
        )
        _emit(
            self.on_event,
            {
                "event": "finalize",
                "step": state.step,
                "tool": finalize_name,
                "keys": list(parsed)[:50],
            },
        )
        return "Finalize received."

    def end_tool_step(self, state: LoopState) -> bool:
        if self.step_had_non_resolving:
            self.consecutive_non_resolving += 1
            if self.consecutive_non_resolving >= self.max_retries:
                logger.warning(
                    "Agent loop for %s exceeded max retries (%d) on unresolved tool calls; exiting",
                    self.ticker,
                    self.max_retries,
                )
                report_call(
                    f"  [agent]  ⚠ exceeded max retries ({self.max_retries}) without resolving — exiting"
                )
                return True
        else:
            self.consecutive_non_resolving = 0
        return False

    def on_text_reply(self, state: LoopState, response: Any) -> str | None:
        content = getattr(response, "content", "") or ""
        # HAR-4 (D-85): a plain-text answer never ends the loop by itself; it
        # is a non-resolving turn like any other (it used to end the loop when
        # it contained "{" or "finalize", skipping the validator, KB-12).
        answered_in_text = "finalize" in content.lower() or "{" in content
        self.consecutive_non_resolving += 1
        if self.consecutive_non_resolving >= self.max_retries:
            logger.warning(
                "Agent loop for %s exceeded max retries (%d) without tool calls; exiting",
                self.ticker,
                self.max_retries,
            )
            report_call(
                f"  [agent]  ⚠ exceeded max retries ({self.max_retries}) without resolving — exiting"
            )
            return None
        if answered_in_text:
            return (
                f"Call {self.finalize_name} with your result as JSON; a plain-text "
                "answer is not accepted."
            )
        return (
            f"Use your tools to investigate, then call {self.finalize_name} when done."
        )

    def finish(self, state: LoopState) -> dict[str, Any] | None:
        final_result = state.final_result
        # Fallback: try to recover JSON from the last AI message.
        if final_result is None:
            for msg in reversed(state.transcript):
                if isinstance(msg, AIMessage):
                    content = getattr(msg, "content", "") or ""
                    json_match = self.recovery_regex.search(content)
                    if json_match:
                        parsed = self.parse_final_result(json_match.group())
                        if parsed is not None:
                            rejection = (
                                self.finalize_validator(parsed)
                                if self.finalize_validator is not None
                                else None
                            )
                            if rejection:
                                # HAR-4: recovered JSON passes the same gate
                                logger.warning(
                                    "Agent for %s: recovered result rejected by "
                                    "the validator: %s",
                                    self.ticker,
                                    rejection,
                                )
                                break
                            final_result = parsed
                            logger.info(
                                "Agent loop: recovered result from final message"
                            )
                            break
        if final_result is None:
            logger.error("Agent for %s: no result produced", self.ticker)
            _emit(self.on_event, {"event": "no_result", "ticker": self.ticker})
            return None
        return final_result
