"""Google ADK workflow for the filings agent (Streamlined Deterministic SEC-First Architecture).

Runs the filing pipeline as a ``harness/orchestration/workflow.Workflow``
(an ADK ``SequentialAgent`` of steps); each step's result replaces the state:

    fetch_filing → xbrl_extract → normalize_bundle →
    hierarchy_agent → validate →
    decide → persist → (guidance if configured) → END
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from gotham.harness.orchestration.workflow import (
    END,
    ReplaceState,
    Route,
    Step,
    Workflow,
)
from gotham.harness.tracing.hooks import with_hooks
from gotham.harness.orchestration.background import (
    BackgroundTask,
    BackgroundTimeoutError,
)
from gotham.harness.orchestration.recovery import DEFAULT_MAX_ATTEMPTS, with_recovery
from gotham.application.filings.steps.decide import make_decide_node
from gotham.application.filings.steps.fetch_filing import make_fetch_filing_node
from gotham.application.filings.steps.guidance import (
    make_guidance_extract_node,
    make_guidance_save_node,
)
from gotham.application.filings.steps.hierarchy import make_hierarchy_agent_node
from gotham.application.filings.steps.normalize import make_normalize_node
from gotham.application.filings.steps.persist import make_persist_node
from gotham.application.filings.agents.breakdowns.agent import (
    make_revenue_cost_breakdown_node,
)
from gotham.application.filings.steps.validate import make_validate_node
from gotham.application.filings.steps.xbrl_extract import make_xbrl_extract_node
from gotham.application.filings.state import FilingAgentState

logger = logging.getLogger(__name__)

# Statuses that short-circuit the remaining pipeline.
_SHORT_CIRCUIT = ("failed", "skipped")


def _named(node_fn: Any, name: str) -> Any:
    """Give a node factory's function a distinct name."""
    node_fn.__name__ = name
    return node_fn


#: Steps that are never re-run on failure (HAR-8, D-88): persist can delete
#: promoted concepts and stale values before it raises, so a retry could act
#: on a half-written filing. A failed persist fails the run; the job retry
#: starts the whole filing again from fetch.
NOT_RETRIED_STEPS = frozenset({"persist_node"})


def _wrap(node_fn: Any, name: str, recover_llm: Any) -> Any:
    """Named node + logging hooks + the generic self-healing retry wrapper."""
    attempts = 1 if name in NOT_RETRIED_STEPS else DEFAULT_MAX_ATTEMPTS
    return with_recovery(
        with_hooks(_named(node_fn, name)), chat_llm=recover_llm, max_attempts=attempts
    )


#: How long the guidance step waits for the background extraction (HAR-9).
GUIDANCE_TIMEOUT_S = 600.0


def _cancel_guidance(state: dict) -> None:
    """Stop the background guidance task when the run ends without it."""
    task = state.get("_guidance_future")
    if task is not None:
        task.cancel()


def _route_after(next_node: str) -> Callable[[dict], str]:
    """Route to *next_node*, or END when the run failed / was skipped."""

    def _route(state: dict) -> str:
        if state.get("status") in _SHORT_CIRCUIT:
            _cancel_guidance(state)
            return "__end__"
        return next_node

    return _route


def _next_or_end(next_node: str) -> Route:
    return Route(_route_after(next_node), (next_node, END))


def build_filing_graph(
    norm_service: Any,
    *,
    enforce_allowed_types: bool = True,
    report_store: Any = None,
    review_chat_llm: Any = None,
    guidance_chat_llm: Any = None,
    mda_provider: Any = None,
    decision_chat_llm: Any = None,
    on_event: Any = None,
    financial_processor: Any = None,
    financial_transformer: Any = None,
    sec_client: Any = None,
    db_collections: Any = None,
    guidance_timeout_s: float = GUIDANCE_TIMEOUT_S,
) -> Workflow:
    """Build the streamlined Google ADK filings-agent workflow."""

    def _route_after_save(state: dict) -> str:
        if state.get("status") == "saved":
            return "extract_guidance"
        _cancel_guidance(state)
        return "__end__"

    guidance_extract_fn = make_guidance_extract_node(
        chat_llm=guidance_chat_llm,
        mda_provider=mda_provider,
        on_event=on_event,
    )
    _norm_node = make_normalize_node(norm_service)

    def _normalize_and_start_guidance(state: dict) -> dict:
        out = _norm_node(state)
        if out.get("status") == "normalized":
            from gotham.infrastructure.config import filings as config

            if config.GUIDANCE_ENABLED:
                out["_guidance_future"] = BackgroundTask(
                    guidance_extract_fn, dict(out), name="filings-guidance"
                )
        return out

    def _await_or_run_guidance(state: dict) -> dict:
        fut = state.get("_guidance_future")
        if fut is not None:
            clean_state = {k: v for k, v in state.items() if k != "_guidance_future"}
            try:
                res = fut.result(timeout=guidance_timeout_s)
                return {
                    **clean_state,
                    "guidance_records": res.get("guidance_records", []),
                    "guidance_extract": res.get("guidance_extract", {}),
                }
            except BackgroundTimeoutError as exc:
                # HAR-9: the task is cancelled; no second (synchronous) run
                logger.warning("guidance extraction %s", exc)
                return {
                    **clean_state,
                    "guidance_records": [],
                    "guidance_extract": {"error": f"guidance {exc}"},
                }
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "parallel guidance future failed (%s); falling back to sync", exc
                )
                return guidance_extract_fn(clean_state)
        return guidance_extract_fn(state)

    sub_agents = [
        Step(
            "fetch_filing",
            _wrap(
                make_fetch_filing_node(
                    sec_client=sec_client, db_collections=db_collections
                ),
                "fetch_filing_node",
                decision_chat_llm,
            ),
            description="Filing discovery and deduplication check.",
        ),
        Step(
            "xbrl_extract",
            _wrap(
                make_xbrl_extract_node(
                    financial_processor=financial_processor,
                    financial_transformer=financial_transformer,
                ),
                "xbrl_extract_node",
                decision_chat_llm,
            ),
            description="XBRL extraction and SEC presentation linkbase + HTML snapshot capture.",
        ),
        Step(
            "normalize_bundle",
            _wrap(
                _normalize_and_start_guidance,
                "normalize_bundle_node",
                decision_chat_llm,
            ),
            description="Normalize extracted statement documents into in-memory bundles.",
        ),
        Step(
            "revenue_cost_breakdowns",
            _wrap(
                make_revenue_cost_breakdown_node(
                    norm_service,
                    chat_llm=review_chat_llm or decision_chat_llm,
                    on_event=on_event,
                ),
                "revenue_cost_breakdown_node",
                decision_chat_llm,
            ),
            description="Ensure 100% Revenue and Cost-of-Revenue dimensional breakdown coverage via SEC HTML fallback agent.",
        ),
        Step(
            "hierarchy_agent",
            _wrap(
                make_hierarchy_agent_node(
                    norm_service, chat_llm=decision_chat_llm, on_event=on_event
                ),
                "hierarchy_agent_node",
                decision_chat_llm,
            ),
            description="Deterministic SEC-first hierarchy compiler with ADK LLM fallback for ambiguous aliases.",
        ),
        Step(
            "validate",
            _wrap(make_validate_node(report_store), "validate_node", decision_chat_llm),
            description="Run deterministic validation suite including SEC presentation diff.",
        ),
        Step(
            "validate_final",
            _wrap(
                make_validate_node(report_store),
                "validate_final_node",
                decision_chat_llm,
            ),
            description="Post-hierarchy validation.",
        ),
        Step(
            "decide",
            _wrap(
                make_decide_node(
                    chat_llm=decision_chat_llm,
                    on_event=on_event,
                    report_store=report_store,
                ),
                "decide_node",
                decision_chat_llm,
            ),
            description="Final write decision policy.",
        ),
        Step(
            "persist",
            _wrap(
                make_persist_node(
                    norm_service, enforce_allowed_types=enforce_allowed_types
                ),
                "persist_node",
                decision_chat_llm,
            ),
            description="Database persistence for primary bundles and missing historical backfill.",
        ),
        Step(
            "extract_guidance",
            _wrap(
                _await_or_run_guidance,
                "extract_guidance_node",
                decision_chat_llm,
            ),
            description="MD&A forward-looking guidance extraction.",
        ),
        Step(
            "save_guidance",
            _wrap(make_guidance_save_node(), "save_guidance_node", decision_chat_llm),
            description="Guidance persistence.",
        ),
    ]

    routes = {
        "fetch_filing": _next_or_end("xbrl_extract"),
        "xbrl_extract": _next_or_end("normalize_bundle"),
        "normalize_bundle": _next_or_end("revenue_cost_breakdowns"),
        "revenue_cost_breakdowns": _next_or_end("validate"),
        "validate": _next_or_end("hierarchy_agent"),
        "hierarchy_agent": _next_or_end("validate_final"),
        "validate_final": _next_or_end("decide"),
        "decide": _next_or_end("persist"),
        "persist": Route(_route_after_save, ("extract_guidance", END)),
        "extract_guidance": "save_guidance",
        "save_guidance": END,
    }

    # SEC filing extraction, hierarchy, validation, and persistence pipeline.
    return Workflow(
        "filing_pipeline_agent",
        sub_agents,
        entry="fetch_filing",
        routes=routes,
        state=ReplaceState(),
        app_name="filings_agent",
    )


def build_guidance_only_graph(
    *,
    guidance_chat_llm: Any = None,
    mda_provider: Any = None,
    decision_chat_llm: Any = None,
    on_event: Any = None,
) -> Workflow:
    """Build a lightweight Google ADK workflow that ONLY extracts and saves guidance.

    Skips XBRL extraction, normalization, hierarchy compilation, validation,
    repair, and financial-statement persistence:

        extract_guidance → save_guidance → END
    """
    sub_agents = [
        Step(
            "extract_guidance",
            _wrap(
                make_guidance_extract_node(
                    chat_llm=guidance_chat_llm,
                    mda_provider=mda_provider,
                    on_event=on_event,
                    force_enabled=True,
                ),
                "extract_guidance_node",
                decision_chat_llm,
            ),
            description="MD&A forward-looking guidance extraction (guidance-only mode).",
        ),
        Step(
            "save_guidance",
            _wrap(
                make_guidance_save_node(force_enabled=True),
                "save_guidance_node",
                decision_chat_llm,
            ),
            description="Guidance persistence (guidance-only mode).",
        ),
    ]
    # guidance-only extraction and persistence pipeline
    return Workflow(
        "guidance_only_pipeline_agent",
        sub_agents,
        entry="extract_guidance",
        routes={"extract_guidance": "save_guidance", "save_guidance": END},
        state=ReplaceState(),
        app_name="filings_agent",
    )


# Convenience alias used by the CLI / entry point.
build_graph = build_filing_graph
