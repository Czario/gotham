"""Company-stage Google ADK workflow (P7 + Complete-Stock Audit).

Runs ONCE per company, after the per-filing loop has finished:

    quarterly_deaccumulation
        → companyfacts_reconciliation
        → merge_duplicate_breakdowns
        → keep_company_lines
        → align_sign_conventions
        → give_metric_keys
        → adjust_stock_splits
        → stock_audit
        → END
"""

from __future__ import annotations

import logging
from typing import Any

from gotham.harness.orchestration.workflow import END, ReplaceState, Step, Workflow
from gotham.harness.tracing.hooks import with_hooks
from gotham.application.filings.steps.company import (
    make_align_signs_node,
    make_company_lines_node,
    make_metric_keys_node,
    make_companyfacts_node,
    make_merge_breakdowns_node,
    make_quarterly_node,
    make_stock_splits_node,
)
from gotham.application.filings.agents.stock_audit.agent import make_stock_audit_node

logger = logging.getLogger(__name__)


def build_company_graph(
    *,
    quarterly_service: Any,
    reconciliation_provider: Any = None,
    enable_reconciliation: bool = True,
    frequencies: tuple[str, ...] = ("annual", "quarterly"),
    include_edge: bool = True,
    target_db: Any = None,
    audit_chat_llm: Any = None,
) -> Workflow:
    """Build the Google ADK company-stage workflow."""
    sub_agents = [
        Step(
            "quarterly_deaccumulation",
            with_hooks(make_quarterly_node(quarterly_service)),
            description="Derive 3-month quarterly statements from YTD statements.",
        ),
        Step(
            "companyfacts_reconciliation",
            with_hooks(
                make_companyfacts_node(
                    reconciliation_provider,
                    enable_reconciliation=enable_reconciliation,
                    frequencies=frequencies,
                    include_edge=include_edge,
                )
            ),
            description="Reconcile missing non-dimensional gaps from SEC companyfacts API.",
        ),
        Step(
            "merge_duplicate_breakdowns",
            with_hooks(make_merge_breakdowns_node(target_db)),
            description="Merge one breakdown stored twice under different axes.",
        ),
        Step(
            "keep_company_lines",
            with_hooks(make_company_lines_node(target_db)),
            description="Give every row its lasting line id.",
        ),
        Step(
            "align_sign_conventions",
            with_hooks(make_align_signs_node(target_db)),
            description="Give each income statement line one sign convention.",
        ),
        Step(
            "give_metric_keys",
            with_hooks(make_metric_keys_node(target_db)),
            description="Say which lines are revenue, net income and the other metrics.",
        ),
        Step(
            "adjust_stock_splits",
            with_hooks(make_stock_splits_node(target_db)),
            description="Put share figures of all periods on the share basis of today.",
        ),
        Step(
            "stock_audit",
            with_hooks(
                make_stock_audit_node(
                    target_db=target_db,
                    chat_llm=audit_chat_llm,
                )
            ),
            description="Complete-stock audit for hierarchy health, cross-period continuity, and scale consistency.",
        ),
    ]

    # Static edges: every step runs whatever the status.
    routes = {
        "quarterly_deaccumulation": "companyfacts_reconciliation",
        "companyfacts_reconciliation": "merge_duplicate_breakdowns",
        "merge_duplicate_breakdowns": "keep_company_lines",
        "keep_company_lines": "align_sign_conventions",
        "align_sign_conventions": "give_metric_keys",
        "give_metric_keys": "adjust_stock_splits",
        "adjust_stock_splits": "stock_audit",
        "stock_audit": END,
    }

    # company-level post-processing and complete-stock audit workflow
    return Workflow(
        "company_pipeline_agent",
        sub_agents,
        entry="quarterly_deaccumulation",
        routes=routes,
        state=ReplaceState(),
        app_name="filings_company_agent",
    )
