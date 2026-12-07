"""P6 guidance save node — persist the extracted guidance and score it.

``save_guidance`` upserts into ``guidance_values`` and scores current guidance
against stored actuals. It never fails a filing run and preserves the incoming
``status``, so post-save routing and the persist receipt are unaffected. The
extraction node it follows is shared (``gotham.application.guidance.node``).
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from gotham.application.filings.runtime import runtime
from gotham.application.guidance.node import filing_period

logger = logging.getLogger(__name__)


def make_guidance_save_node(*, force_enabled: bool = False) -> Callable[[dict], dict]:
    """Build the ``save_guidance`` node (upsert + score; never fails the run)."""

    def save_guidance_node(state: dict) -> dict:
        rt = runtime()
        config = rt.settings
        upsert_guidance_records = rt.guidance.upsert_guidance_records
        score_guidance_for_cik = rt.guidance.score_guidance_for_cik

        if not force_enabled and not config.GUIDANCE_ENABLED:
            return {**state, "guidance_save": {"status": "disabled"}}

        records = state.get("guidance_records") or []
        cik = state.get("cik")
        if not records or not cik:
            return {
                **state,
                "guidance_save": {"status": "no_records", "records": len(records)},
            }

        period = filing_period(state)
        if period is None:
            return {**state, "guidance_save": {"status": "no_period"}}

        summary: dict[str, Any] = {"status": "skipped"}
        try:
            upsert_summary = upsert_guidance_records(
                str(cik),
                records,
                accession_number=state.get("accession_number"),
                form_type=str(state.get("form_type") or "10-K"),
                filing_period=period,
            )
            summary = {"status": "saved", **upsert_summary}
        except Exception as exc:  # noqa: BLE001 — guidance never fails a run
            logger.warning("guidance: upsert failed for %s: %s", cik, exc)
            return {**state, "guidance_save": {"status": "failed", "error": str(exc)}}

        try:
            summary["score"] = score_guidance_for_cik(str(cik), period)
        except Exception as exc:  # noqa: BLE001
            logger.warning("guidance: scoring failed for %s: %s", cik, exc)
            summary["score"] = {"status": "failed", "error": str(exc)}

        logger.info(
            "guidance: saved %s record(s) for CIK %s (demoted=%s, scored=%s)",
            summary.get("upserted"),
            cik,
            summary.get("demoted"),
            (summary.get("score") or {}).get("scored"),
        )
        return {**state, "guidance_save": summary}

    return save_guidance_node
