"""Generic tool-calling agent loop (ReAct-style).

Ported from the earning_agent extraction loop, with the 8-K-specific number
parsing removed.  The filings agent's terminal tool returns *decisions*
(validation resolution, repair proposals, hierarchy placement, guidance
records) rather than raw extracted numbers, so the loop only needs to:

    system prompt → model with bound tools → execute tool calls →
    feed results back → … → terminal finalize tool.

The loop is OPEN-ENDED by default: it runs until the agent calls the terminal
finalize tool (or a provider error occurs).  Pass ``max_steps`` for a hard cap.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable

from langchain_core.messages import AIMessage, ToolMessage

from gotham.application.filings.agents.guidance.prompts import FINALIZE_DESCRIPTION
from gotham.infrastructure.config.filings import LLM_PROVIDER
from gotham.harness.tracing.hooks import report_call, report_detail
from gotham.harness.context.assembly import initial_messages, user_message
from gotham.harness.tools.caps import cap_tool_result
from gotham.harness.tools.registry import ToolRegistry
from gotham.harness.loop.agent import run_loop
from gotham.harness.loop.policies import LoopPolicy, LoopState
from gotham.infrastructure.llm.factory import build_filings_chat_llm as build_chat_llm

logger = logging.getLogger(__name__)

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


class AgentProviderError(RuntimeError):
    """A provider/API failure that must remain visible to callers."""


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
        if result.startswith("Tool error:"):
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
    cleaned = (
        raw.strip()
        .removeprefix("```json")
        .removeprefix("```")
        .removesuffix("```")
        .strip()
    )
    brace = cleaned.find("{")
    if brace > 0:
        cleaned = cleaned[brace:]
    end_brace = cleaned.rfind("}")
    if end_brace >= 0:
        cleaned = cleaned[: end_brace + 1]
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _build_finalize_tool(name: str, description: str):
    """Create the terminal tool the agent must call with its JSON result."""
    from langchain_core.tools import tool as _lc_tool

    @_lc_tool
    def finalize_tool(result_json: str) -> str:
        """Call this when done. Pass a JSON string with all results."""
        return result_json

    finalize_tool.name = name
    finalize_tool.description = description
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


def run_agent_loop(
    system_prompt: str,
    initial_message: str,
    tools: list,
    *,
    ticker: str = "?",
    max_steps: int | None = None,
    max_retries: int | None = None,
    finalize_name: str = "finalize_review",
    finalize_description: str = FINALIZE_DESCRIPTION,
    parse_final_result: Callable[[str], dict[str, Any] | None] | None = None,
    recovery_regex: re.Pattern | None = None,
    chat_llm: Any = None,
    on_event: Callable[[dict], None] | None = None,
    before_tool_callback: Callable[[str, dict[str, Any]], Any] | None = None,
    after_tool_callback: Callable[[str, dict[str, Any], Any], Any] | None = None,
    finalize_validator: Callable[[dict[str, Any]], str | None] | None = None,
    role: str | None = None,
) -> dict[str, Any] | None:
    """Run the tool-calling agent loop.

    Args:
        system_prompt: Full system prompt.
        initial_message: First human message.
        tools: LangChain tools; the terminal finalize tool is appended.
        ticker: For logging / progress.
        max_steps: Optional hard step cap (defaults to ``config.AGENT_MAX_STEPS``).
        max_retries: Max consecutive non-resolving turns before exiting (capped at 3).
        finalize_name: Name of the terminal tool.
        finalize_description: Docstring for the terminal tool.
        parse_final_result: Parser for the terminal tool's JSON string.
            Defaults to :func:`parse_json_object`.
        recovery_regex: Pattern used to recover a final JSON blob from the last
            AI message when the agent never called the terminal tool.
        chat_llm: Pre-built tool-calling chat model (tests / dependency
            injection).  When ``None``, ``build_chat_llm()`` is used.
        on_event: Optional structured event sink.  Receives dicts such as
            ``{"event": "tool_call", "step": n, "tool": name, "args": {...}}``
            — used by the audit trail (P7).

    Returns:
        The parsed final result dict, or ``None`` if the agent produced none.
    """
    from gotham.infrastructure.config import filings as config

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

    all_tools = list(tools) + [
        _build_finalize_tool(finalize_name, finalize_description)
    ]

    if chat_llm is None:
        try:
            chat_llm = build_chat_llm(role=role)
        except ValueError as exc:
            logger.warning("Agent loop unavailable for %s: %s", ticker, exc)
            return None

    if _ENGINE == "adk":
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
            ),
            system_prompt=system_prompt,
            initial_message=initial_message,
            tools=tools,
            chat_llm=chat_llm,
            max_steps=effective_max_steps,
        )

    llm_with_tools = chat_llm.bind_tools(all_tools)
    registry = ToolRegistry(all_tools)
    messages: list = initial_messages(system_prompt, initial_message)

    final_result: dict[str, Any] | None = None
    consecutive_non_resolving = 0
    seen_tool_calls: dict[str, int] = {}
    tool_name_counts: dict[str, int] = {}

    steps = range(1, effective_max_steps + 1)

    diag_handler = _NetworkDiagnosticHandler()
    watched_loggers = [
        logging.getLogger("openai._base_client"),
        logging.getLogger("openai"),
        logging.getLogger("httpx"),
    ]
    for wl in watched_loggers:
        wl.addHandler(diag_handler)

    try:
        for step in steps:
            provider_str = LLM_PROVIDER or "llm"
            report_detail(f"calling {provider_str}...")
            _emit(
                on_event, {"event": "llm_step", "step": step, "provider": LLM_PROVIDER}
            )

            try:
                _t0 = time.perf_counter()
                response = llm_with_tools.invoke(messages)
                _elapsed = time.perf_counter() - _t0
            except Exception as exc:
                # Preserve the provider's exact status/body for the operator.
                detail = f"{type(exc).__name__}: {exc}"
                logger.error(
                    "Agent LLM call failed for %s — %s",
                    ticker,
                    detail,
                    exc_info=True,
                )
                report_call(f"    ✗ {provider_str} error: {detail[:300]}")
                _emit(
                    on_event,
                    {"event": "provider_error", "step": step, "detail": detail[:800]},
                )
                raise AgentProviderError(
                    f"LLM provider failed at agent call: {detail}"
                ) from exc

            messages.append(response)

            tool_calls = getattr(response, "tool_calls", None) or []
            if not tool_calls:
                content = getattr(response, "content", "") or ""
                if "finalize" in content.lower() or "{" in content:
                    break
                consecutive_non_resolving += 1
                if consecutive_non_resolving >= effective_max_retries:
                    logger.warning(
                        "Agent loop for %s exceeded max retries (%d) without tool calls; exiting",
                        ticker,
                        effective_max_retries,
                    )
                    report_call(
                        f"  [agent]  ⚠ exceeded max retries ({effective_max_retries}) without resolving — exiting"
                    )
                    break
                messages.append(
                    user_message(
                        (
                            "Use your tools to investigate, then call "
                            f"{finalize_name} when done."
                        )
                    )
                )
                continue

            tool_messages: list[ToolMessage] = []
            step_had_non_resolving = False
            # Always execute action/inspection tools BEFORE the terminal finalize tool
            # when the model emits multiple tool calls in a single turn.
            ordered_tool_calls = sorted(
                tool_calls,
                key=lambda tc: 1 if tc.get("name", "") == finalize_name else 0,
            )
            for tc in ordered_tool_calls:
                tool_name = tc.get("name", "")
                tool_args = tc.get("args", {})
                tool_call_id = tc.get("id", "")

                call_sig = (
                    f"{tool_name}:{json.dumps(tool_args, sort_keys=True, default=str)}"
                )
                seen_tool_calls[call_sig] = seen_tool_calls.get(call_sig, 0) + 1
                if seen_tool_calls[call_sig] > 1:
                    step_had_non_resolving = True
                if tool_name in (
                    "propose_hierarchy",
                    "preview_hierarchy",
                    "check_hierarchy",
                    "lint_hierarchy",
                    "check_signs",
                ):
                    tool_name_counts[tool_name] = tool_name_counts.get(tool_name, 0) + 1
                    if tool_name_counts[tool_name] > effective_max_retries:
                        step_had_non_resolving = True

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
                    on_event,
                    {
                        "event": "tool_call",
                        "step": step,
                        "tool": tool_name,
                        "args": tool_args,
                    },
                )

                if tool_name == finalize_name:
                    _t_fin = time.perf_counter()
                    raw_result = tool_args.get("result_json", "")
                    result_str = (
                        raw_result
                        if isinstance(raw_result, str)
                        else json.dumps(raw_result)
                    )
                    logger.info(
                        "Agent finalize JSON for %s: %s", ticker, result_str[:1000]
                    )

                    parsed = parse_final_result(result_str)
                    _fin_dur = time.perf_counter() - _t_fin
                    if parsed is None:
                        step_had_non_resolving = True
                        report_call(
                            f"  [tool]  ✗ {finalize_name} — could not parse result JSON"
                        )
                        tool_messages.append(
                            ToolMessage(
                                content="Failed to parse result JSON. Ensure it is a valid JSON object.",
                                tool_call_id=tool_call_id,
                            )
                        )
                    else:
                        validation_err = (
                            finalize_validator(parsed)
                            if callable(finalize_validator)
                            else None
                        )
                        if validation_err:
                            step_had_non_resolving = True
                            report_call(
                                f"  [tool]  ⚠ {finalize_name} rejected by verifier: {validation_err[:120]}"
                            )
                            tool_messages.append(
                                ToolMessage(
                                    content=f"Cannot finalize yet: {validation_err}",
                                    tool_call_id=tool_call_id,
                                )
                            )
                        else:
                            final_result = parsed
                            logger.info(
                                "Agent finalize for %s: %d key(s)",
                                ticker,
                                len(final_result),
                            )
                            _emit(
                                on_event,
                                {
                                    "event": "finalize",
                                    "step": step,
                                    "tool": finalize_name,
                                    "keys": list(final_result)[:50],
                                },
                            )
                            tool_messages.append(
                                ToolMessage(
                                    content="Finalize received.",
                                    tool_call_id=tool_call_id,
                                )
                            )
                            messages.extend(tool_messages)
                            break
                    continue

                if callable(before_tool_callback):
                    cb_override = before_tool_callback(tool_name, tool_args)
                    if cb_override is not None:
                        tool_messages.append(
                            ToolMessage(
                                content=str(cb_override), tool_call_id=tool_call_id
                            )
                        )
                        continue

                result, _tool_dur = registry.invoke(tool_name, tool_args)

                if callable(after_tool_callback):
                    post_res = after_tool_callback(tool_name, tool_args, result)
                    if post_res is not None:
                        result = post_res

                if _is_non_resolving_tool_result(tool_name, result):
                    step_had_non_resolving = True

                tool_summary = _summarize_tool_result(tool_name, result, _tool_dur)
                logger.info(
                    "Agent tool result for %s → %s (%.1fs)",
                    ticker,
                    tool_summary,
                    _elapsed,
                )

                result = cap_tool_result(tool_name, result, _TOOL_RESULT_CAPS)
                tool_messages.append(
                    ToolMessage(content=str(result), tool_call_id=tool_call_id)
                )

            messages.extend(tool_messages)
            if final_result is not None:
                break
            if step_had_non_resolving:
                consecutive_non_resolving += 1
                if consecutive_non_resolving >= effective_max_retries:
                    logger.warning(
                        "Agent loop for %s exceeded max retries (%d) on unresolved tool calls; exiting",
                        ticker,
                        effective_max_retries,
                    )
                    report_call(
                        f"  [agent]  ⚠ exceeded max retries ({effective_max_retries}) without resolving — exiting"
                    )
                    break
            else:
                consecutive_non_resolving = 0
    finally:
        for wl in watched_loggers:
            wl.removeHandler(diag_handler)

    # Fallback: try to recover JSON from the last AI message.
    if final_result is None:
        for msg in reversed(messages):
            if isinstance(msg, AIMessage):
                content = getattr(msg, "content", "") or ""
                json_match = recovery_regex.search(content)
                if json_match:
                    parsed = parse_final_result(json_match.group())
                    if parsed is not None:
                        final_result = parsed
                        logger.info("Agent loop: recovered result from final message")
                        break

    if final_result is None:
        logger.error("Agent for %s: no result produced", ticker)
        _emit(on_event, {"event": "no_result", "ticker": ticker})
        return None

    return final_result


# ── ADK engine policy (Stage 4, C7) ──────────────────────────────────────────

#: "legacy" runs the loop above; "adk" runs ``harness/loop/agent.py`` with
#: ``FilingsLoopPolicy``. Removed with the legacy loop in C7c.
_ENGINE = "legacy"


def _run_on_adk(policy: "FilingsLoopPolicy", **kwargs: Any) -> dict[str, Any] | None:
    diag_handler = _NetworkDiagnosticHandler()
    watched_loggers = [
        logging.getLogger("openai._base_client"),
        logging.getLogger("openai"),
        logging.getLogger("httpx"),
    ]
    for wl in watched_loggers:
        wl.addHandler(diag_handler)
    try:
        return run_loop(policy, **kwargs)
    finally:
        for wl in watched_loggers:
            wl.removeHandler(diag_handler)


class FilingsLoopPolicy(LoopPolicy):
    """The filings loop's decisions, step for step as the legacy loop made them."""

    stop_after_finalize = True

    def __init__(
        self,
        *,
        ticker: str,
        max_retries: int,
        finalize_name: str,
        finalize_description: str,
        parse_final_result: Callable[[str], dict[str, Any] | None],
        recovery_regex: re.Pattern,
        on_event: Callable[[dict], None] | None,
        before_tool_callback: Callable[[str, dict[str, Any]], Any] | None,
        after_tool_callback: Callable[[str, dict[str, Any], Any], Any] | None,
        finalize_validator: Callable[[dict[str, Any]], str | None] | None,
    ) -> None:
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

    def bind_tools(self, chat_llm: Any, all_tools: list[Any]) -> Any:
        bound = chat_llm.bind_tools(all_tools)
        self.registry = ToolRegistry(all_tools)
        return bound

    def call_model(self, state: LoopState, bound_llm: Any, messages: list[Any]) -> Any:
        step = state.step
        self.step_had_non_resolving = False
        provider_str = LLM_PROVIDER or "llm"
        report_detail(f"calling {provider_str}...")
        _emit(
            self.on_event, {"event": "llm_step", "step": step, "provider": LLM_PROVIDER}
        )
        try:
            _t0 = time.perf_counter()
            response = bound_llm.invoke(messages)
            self.elapsed = time.perf_counter() - _t0
        except Exception as exc:
            # Preserve the provider's exact status/body for the operator.
            detail = f"{type(exc).__name__}: {exc}"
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
            raise AgentProviderError(
                f"LLM provider failed at agent call: {detail}"
            ) from exc
        return response

    def order_tool_calls(self, tool_calls: list[dict]) -> list[dict]:
        # Always execute action/inspection tools BEFORE the terminal finalize tool
        # when the model emits multiple tool calls in a single turn.
        return sorted(
            tool_calls,
            key=lambda tc: 1 if tc.get("name", "") == self.finalize_name else 0,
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
        return str(result)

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
        if "finalize" in content.lower() or "{" in content:
            return None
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
