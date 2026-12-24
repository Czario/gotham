"""Company-level stage nodes (P7).

Runs once per company, after all of its filings have been processed by the
filing graph:

* ``quarterly_deaccumulation`` — derives quarterly deltas from the accumulated
  income/cashflow statements (``PeriodBasedFinancialCalculationService``).
* ``companyfacts_reconciliation`` — the SEC companyfacts gap-fill backstop
  (``CompanyFactsReconciliationService``), insert-only with
  ``source='sec_companyfacts'`` provenance.

Every node is best-effort: it records its own status and never raises.  A node
never downgrades an existing ``failed`` status, so an earlier failure stays
visible in the company summary.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Iterable

logger = logging.getLogger(__name__)


def _next_status(state: dict, default: str) -> str:
    """Preserve ``failed``; otherwise advance to *default*."""
    return "failed" if state.get("status") == "failed" else default


def make_quarterly_node(quarterly_service: Any) -> Callable[[dict], dict]:
    """Build the ``quarterly_deaccumulation`` node."""

    def quarterly_deaccumulation_node(state: dict) -> dict:
        statements = state.get("quarterly_statements") or []
        cik = state.get("cik")
        if not statements or not cik:
            return {
                **state,
                "deaccumulation": {"status": "no_statements", "statements": 0},
                "status": _next_status(state, "deaccumulated"),
            }

        logger.info(
            "quarterly: deaccumulating %d statement(s) for CIK %s",
            len(statements),
            cik,
        )
        try:
            quarterly_service.process_company_from_statements(str(cik), statements)
        except Exception as exc:  # noqa: BLE001 — derived data, never fatal
            logger.error(
                "quarterly deaccumulation failed for %s: %s", cik, exc, exc_info=True
            )
            return {
                **state,
                "deaccumulation": {
                    "status": "failed",
                    "statements": len(statements),
                    "error": str(exc),
                },
                "status": "failed",
            }
        return {
            **state,
            "deaccumulation": {"status": "ok", "statements": len(statements)},
            "status": _next_status(state, "deaccumulated"),
        }

    return quarterly_deaccumulation_node


def make_companyfacts_node(
    reconciliation_provider: Any = None,
    *,
    enable_reconciliation: bool = True,
    frequencies: Iterable[str] = ("annual", "quarterly"),
    include_edge: bool = True,
) -> Callable[[dict], dict]:
    """Build the ``companyfacts_reconciliation`` node.

    *reconciliation_provider* is a zero-arg callable returning the service (or
    ``None``); the scraper passes its lazy builder so the service is only
    constructed when reconciliation actually runs.
    """

    def companyfacts_reconciliation_node(state: dict) -> dict:
        cik = state.get("cik")
        enabled = state.get("enable_reconciliation")
        if enabled is None:
            enabled = enable_reconciliation
        if not enabled:
            return {
                **state,
                "reconciliation": {"status": "disabled", "filled": 0},
                "status": _next_status(state, "reconciled"),
            }

        service = None
        if callable(reconciliation_provider):
            try:
                service = reconciliation_provider()
            except Exception as exc:  # noqa: BLE001
                logger.warning("companyfacts service unavailable for %s: %s", cik, exc)
        elif reconciliation_provider is not None:
            service = reconciliation_provider

        if service is None:
            return {
                **state,
                "reconciliation": {"status": "unavailable", "filled": 0},
                "status": _next_status(state, "reconciled"),
            }

        padded = str(cik or "").zfill(10)
        by_frequency: dict[str, Any] = {}
        filled = 0
        withheld = 0
        try:
            for freq in frequencies:
                stats = service.reconcile_company(
                    padded, frequency=freq, include_edge=include_edge
                )
                by_frequency[freq] = stats
                filled += int((stats or {}).get("filled", 0) or 0)
                withheld += int((stats or {}).get("skipped_unverified", 0) or 0)
        except Exception as exc:  # noqa: BLE001 — backstop only
            logger.warning(
                "companyfacts reconciliation failed for %s: %s", cik, exc, exc_info=True
            )
            return {
                **state,
                "reconciliation": {
                    "status": "failed",
                    "filled": filled,
                    "error": str(exc),
                },
                "status": "failed",
            }

        if filled:
            logger.info("companyfacts: filled %d gap value(s) for CIK %s", filled, cik)
        return {
            **state,
            "reconciliation": {
                "status": "withheld" if withheld else "ok",
                "filled": filled,
                "withheld_unverified": withheld,
                "by_frequency": by_frequency,
            },
            "status": _next_status(state, "reconciled"),
        }

    return companyfacts_reconciliation_node


def make_merge_breakdowns_node(target_db: Any) -> Callable[[dict], dict]:
    """Build the ``merge_duplicate_breakdowns`` node (D-193)."""

    def merge_duplicate_breakdowns_node(state: dict) -> dict:
        cik = state.get("cik")
        if target_db is None or not cik:
            return {**state, "status": _next_status(state, "breakdowns_merged")}
        try:
            from gotham.application.normalization.duplicate_breakdowns import (
                merge_duplicate_breakdowns,
            )

            stats = merge_duplicate_breakdowns(target_db, str(cik))
        except Exception as exc:  # noqa: BLE001 - cleanup, never fatal
            logger.warning("merge_duplicate_breakdowns failed for %s: %s", cik, exc)
            stats = {"error": str(exc)}
        return {
            **state,
            "breakdown_merge": stats,
            "status": _next_status(state, "breakdowns_merged"),
        }

    return merge_duplicate_breakdowns_node


def _recalculate_q4_for_unified_lines(
    target_db: Any, cik: str, unified_line_ids: Iterable[str]
) -> int:
    """Recalculate Q4 across all fiscal years for annual rows whose ``line_id`` was
    just unified with a quarterly row during ``keep_company_lines``."""
    lids = [str(x) for x in unified_line_ids if x]
    if not lids:
        return 0
    annual_docs = list(
        target_db["normalized_concepts_annual"].find(
            {"cik": cik, "line_id": {"$in": lids}}, {"_id": 1}
        )
    )
    raw_cids = [d["_id"] for d in annual_docs if d.get("_id") is not None]
    if not raw_cids:
        return 0
    years = sorted(
        {
            int(y)
            for y in target_db["concept_values_annual"].distinct(
                "reporting_period.fiscal_year",
                {"cik": cik, "concept_id": {"$in": raw_cids}},
            )
            if isinstance(y, int) and not isinstance(y, bool)
        }
    )
    if not years:
        return 0
    from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year

    cid_strs = {str(cid) for cid in raw_cids}
    recomputed = 0
    for fy in years:
        written = auto_calculate_q4_for_fiscal_year(
            target_db, cik, fy, only_annual_concept_ids=cid_strs
        )
        recomputed += sum(written.values())
    return recomputed


def _lines_with_q4_due(target_db: Any, cik: str) -> list[str]:
    """Annual lines that a quarterly row joined since their Q4 was last calculated, also
    while a filing was saved or in a load that was cut off (D-250)."""
    from gotham.domain.concepts.line_survivors import build_survivor_map, survivor

    docs = list(
        target_db["company_lines"].find(
            {"cik": cik}, {"_id": 0, "line_id": 1, "merged_into": 1, "q4_due": 1}
        )
    )
    survivors = build_survivor_map(docs)
    return sorted(
        {survivor(survivors, str(d["line_id"])) for d in docs if d.get("q4_due")}
    )


def make_align_signs_node(target_db: Any) -> Callable[[dict], dict]:
    """Build the ``align_sign_conventions`` node (D-218)."""

    def align_sign_conventions_node(state: dict) -> dict:
        cik = state.get("cik")
        if target_db is None or not cik:
            return {**state, "status": _next_status(state, "signs_aligned")}
        try:
            from gotham.application.normalization.sign_alignment import (
                align_sign_conventions,
            )

            from gotham.application.normalization.section_totals import (
                settle_sections,
            )

            stats = align_sign_conventions(target_db, str(cik))
            due = _lines_with_q4_due(target_db, str(cik))
            if due:
                q4_recomputed = _recalculate_q4_for_unified_lines(
                    target_db, str(cik), due
                )
                target_db["company_lines"].update_many(
                    {"cik": str(cik), "q4_due": True}, {"$unset": {"q4_due": ""}}
                )
                if q4_recomputed:
                    stats = {**stats, "q4_recomputed": q4_recomputed}
            # last: the totals it compares with are final now (D-292 to D-297)
            stats = {**stats, "sections": settle_sections(target_db, str(cik))}
        except Exception as exc:  # noqa: BLE001 - cleanup, never fatal
            logger.warning("align_sign_conventions failed for %s: %s", cik, exc)
            stats = {"error": str(exc)}
        return {
            **state,
            "sign_alignment": stats,
            "status": _next_status(state, "signs_aligned"),
        }

    return align_sign_conventions_node


def make_company_lines_node(target_db: Any) -> Callable[[dict], dict]:
    """Build the ``keep_company_lines`` node (D-236): rows the earlier steps added or
    merged get their lasting line id, and every row a path of its own (D-240)."""

    def keep_company_lines_node(state: dict) -> dict:
        cik = state.get("cik")
        if target_db is None or not cik:
            return {**state, "status": _next_status(state, "lines_kept")}
        try:
            from gotham.application.normalization.filing_lines import (
                give_unique_paths,
                keep_lines_of_company,
                settle_breakdown_links,
                uncross_lines,
            )
            from gotham.application.normalization.runtime import runtime
            from gotham.application.normalization.semantic_line_links import (
                link_semantic_cadence_lines,
            )

            repo = runtime().company_lines(target_db)
            unified_lids: list[str] = []
            semantic: dict[str, int] = {}
            stats: dict[str, Any] = {
                "new": keep_lines_of_company(repo, str(cik), unified_out=unified_lids),
                "uncrossed": uncross_lines(repo, str(cik)),
                "semantic_linked": link_semantic_cadence_lines(
                    repo, str(cik), unified_out=unified_lids, stats_out=semantic
                ),
                "moved": give_unique_paths(repo, str(cik)),
            }
            stats.update(semantic)
            # last: a link is read from the final paths (D-345)
            relinked = settle_breakdown_links(repo, str(cik))
            if relinked:
                stats["relinked"] = len(relinked)
            if unified_lids:
                stats["unified_line_ids"] = unified_lids
        except Exception as exc:  # noqa: BLE001 - the next load gives the ids
            logger.error("keep_company_lines failed for %s: %s", cik, exc)
            stats = {"error": str(exc)}
        return {
            **state,
            "company_lines": stats,
            "status": _next_status(state, "lines_kept"),
        }

    return keep_company_lines_node


def make_metric_keys_node(target_db: Any) -> Callable[[dict], dict]:
    """Build the ``give_metric_keys`` node (D-244): the lines that are a metric, such as
    revenue, get its key. Needs the line ids of ``keep_company_lines``."""

    def give_metric_keys_node(state: dict) -> dict:
        cik = state.get("cik")
        if target_db is None or not cik:
            return {**state, "status": _next_status(state, "metrics_given")}
        try:
            from gotham.application.normalization.metric_keys import give_metric_keys
            from gotham.application.normalization.runtime import runtime

            plan = give_metric_keys(runtime().company_lines(target_db), str(cik))
            stats: dict[str, Any] = {
                "lines": len(plan.metrics),
                "review": sorted(plan.review),
            }
        except Exception as exc:  # noqa: BLE001 - the next load gives the keys
            logger.error("give_metric_keys failed for %s: %s", cik, exc)
            stats = {"error": str(exc)}
        return {
            **state,
            "metric_keys": stats,
            "status": _next_status(state, "metrics_given"),
        }

    return give_metric_keys_node


def make_stock_splits_node(target_db: Any) -> Callable[[dict], dict]:
    """Build the ``adjust_stock_splits`` node (D-344): share counts and per-share figures
    get their value after later stock splits beside the filed one."""

    def adjust_stock_splits_node(state: dict) -> dict:
        cik = state.get("cik")
        if target_db is None or not cik:
            return {**state, "status": _next_status(state, "splits_adjusted")}
        try:
            from gotham.application.normalization.runtime import runtime
            from gotham.application.normalization.stock_splits import (
                adjust_company_for_splits,
            )

            repo = runtime().stock_splits(target_db)
            stats: dict[str, Any] = dict(
                adjust_company_for_splits(repo, str(cik)).counts()
            )
        except Exception as exc:  # noqa: BLE001 - the next load adjusts them
            logger.error("adjust_stock_splits failed for %s: %s", cik, exc)
            stats = {"error": str(exc)}
        return {
            **state,
            "stock_splits": stats,
            "status": _next_status(state, "splits_adjusted"),
        }

    return adjust_stock_splits_node
