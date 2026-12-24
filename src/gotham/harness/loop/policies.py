"""Loop policies: what an agent loop decides at each step (Stage 4, C7).

The ADK engine (``harness/loop/agent.py``) runs the model -> tools -> model
cycle; a ``LoopPolicy`` makes every decision the two legacy loops made
differently (call order, finalize handling, nudges, retry limits, invalid
tool calls, step-cap reporting, result recovery). One policy object serves
one run and may keep counters on itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


#: Description of the terminal ``finalize_*`` tool when a caller gives none;
#: each pipeline passes its own contract (D-140).
DEFAULT_FINALIZE_DESCRIPTION = (
    "Call this when you are done. Pass a single JSON object string containing "
    "your final result (decisions, findings, or records)."
)


@dataclass
class LoopState:
    """What the engine knows about the run so far."""

    step: int = 0
    max_steps: int = 1
    final_result: Optional[dict[str, Any]] = None
    transcript: list[Any] = field(default_factory=list)


class LoopPolicy:
    """Hooks the engine calls; subclasses reproduce one loop's behavior."""

    #: Ignore the remaining tool calls of a turn once a result is final.
    stop_after_finalize: bool = False

    def finalize_tool(self) -> Any:
        """The terminal tool the agent calls with its JSON result."""
        raise NotImplementedError

    def bind_tools(self, chat_llm: Any, all_tools: list[Any]) -> Any:
        return chat_llm.bind_tools(all_tools)

    def prepare_messages(self, state: LoopState, messages: list[Any]) -> list[Any]:
        """The messages to send at step ``state.step`` (they replace the transcript)."""
        return messages

    def step_warning(self, state: LoopState) -> Optional[str]:
        """A user turn to add before step ``state.step``'s model call, or None."""
        return None

    def call_model(self, state: LoopState, bound_llm: Any, messages: list[Any]) -> Any:
        """Call the model for step ``state.step``; report and wrap errors."""
        raise NotImplementedError

    def order_tool_calls(self, tool_calls: list[dict]) -> list[dict]:
        return list(tool_calls)

    def invalid_tool_calls(self, response: Any) -> list[dict]:
        """Calls the provider could not parse that get an error reply."""
        return []

    def run_tool_call(self, state: LoopState, call: dict) -> str:
        """Run one tool call; return the text the model gets back."""
        raise NotImplementedError

    def invalid_call_reply(self, state: LoopState, call: dict) -> str:
        raise NotImplementedError

    def end_tool_step(self, state: LoopState) -> bool:
        """After a turn's tool calls (no final result yet): True to stop."""
        return False

    def on_text_reply(self, state: LoopState, response: Any) -> Optional[str]:
        """A reply without tool calls: the nudge text, or None to stop."""
        raise NotImplementedError

    def on_step_cap(self, state: LoopState) -> None:
        """The step cap ended the run."""

    def finish(self, state: LoopState) -> Optional[dict[str, Any]]:
        """The run's result (may recover one from the transcript)."""
        return state.final_result
