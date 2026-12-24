"""Shared forward-looking guidance extraction (D-140).

The ``extract_guidance`` node reads MD&A text with navigation tools, runs
the guidance agent loop and normalizes the reported records to the
``guidance_values`` schema. No database access; never fails a run.

Both pipelines use it: the filings graph (10-K / 10-Q MD&A) and the earnings
guidance-only graph (8-K / 6-K text). Its settings and MD&A source come from
the installed :class:`GuidanceRuntime`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional, Protocol

from gotham.application.guidance.extraction import (
    normalize_guidance_records as _normalize_guidance_records,
)
from gotham.application.runtime import Slot
from gotham.harness.orchestration.background import BackgroundCancelledError
from gotham.domain.periods.filing_period import (
    DetectedPeriod,
    build_detected_period,
    format_period_label,
)

logger = logging.getLogger(__name__)


class GuidanceSettings(Protocol):
    GUIDANCE_ENABLED: bool
    GUIDANCE_LLM_ENABLED: bool
    GUIDANCE_MAX_RECORDS: int


@dataclass(frozen=True)
class GuidanceRuntime:
    settings: GuidanceSettings
    #: the filing's MD&A text for a run state (``None`` when none is found)
    mda_provider: Callable[[dict], Optional[str]]


RUNTIME: Slot[GuidanceRuntime] = Slot("guidance")


def configure_guidance(runtime: GuidanceRuntime) -> None:
    RUNTIME.install(runtime)


def normalize_guidance_records(
    raw_records: Any,
    filing_period: Any,
    doc_currency: str | None = None,
    *,
    max_records: int = 15,
) -> tuple[list[dict[str, Any]], list[str]]:
    """The shared normalizer, USD-gated (the guidance pass's contract)."""
    return _normalize_guidance_records(
        raw_records,
        filing_period,
        doc_currency,
        usd_only=True,
        max_records=max_records,
    )


def _normalize_unit(unit: Any) -> str:
    text = str(unit or "").upper().strip()
    if ":" in text:
        text = text.split(":")[-1]
    return text


def filing_currency(bundles: Iterable[Any]) -> str:
    """Best-effort reporting currency from the bundles' XBRL units."""
    units: set[str] = set()
    for bundle in bundles or []:
        for item in getattr(bundle, "concepts", None) or []:
            if not isinstance(item, dict):
                continue
            unit = _normalize_unit(item.get("unit"))
            if unit:
                units.add(unit)
    if not units:
        return "USD"
    if units == {"USD"}:
        return "USD"
    # A single non-USD unit is a genuine signal; mixed units stay USD-gated by
    # the normalizer (which refuses non-USD monetary values).
    if len(units) == 1:
        return next(iter(units))
    return "USD"


def filing_period(state: dict) -> Optional[DetectedPeriod]:
    reporting_period = state.get("reporting_period")
    if not reporting_period:
        bundles = state.get("bundles") or []
        if bundles:
            reporting_period = getattr(bundles[0], "reporting_period", None)
    return build_detected_period(
        reporting_period, form_type=str(state.get("form_type") or "")
    )


def make_guidance_extract_node(
    *,
    chat_llm: Any = None,
    mda_provider: Optional[Callable[[dict], Optional[str]]] = None,
    on_event: Any = None,
    force_enabled: bool = False,
) -> Callable[[dict], dict]:
    """Build the ``extract_guidance`` node."""

    def extract_guidance_node(state: dict) -> dict:
        from gotham.harness.loop.filings_loop import run_agent_loop
        from gotham.harness.tools.documents import build_mda_tools
        from gotham.application.guidance.prompts import (
            GUIDANCE_FINALIZE_DESCRIPTION,
            GUIDANCE_SYSTEM_PROMPT,
        )

        runtime = RUNTIME.get()
        config = runtime.settings

        if not force_enabled and not config.GUIDANCE_ENABLED:
            return {
                **state,
                "guidance_records": [],
                "guidance_extract": {"status": "disabled"},
            }

        period = filing_period(state)
        if period is None:
            logger.info("guidance: no usable reporting period for %s", state.get("cik"))
            return {
                **state,
                "guidance_records": [],
                "guidance_extract": {"status": "no_period"},
            }

        text = state.get("mda_text")
        if not text:
            provider = mda_provider or runtime.mda_provider
            try:
                text = provider(state)
            except Exception as exc:  # noqa: BLE001
                logger.warning("guidance: MD&A provider failed: %s", exc)
                text = None
        if not text:
            return {
                **state,
                "guidance_records": [],
                "guidance_extract": {"status": "no_mda_text"},
            }

        currency = filing_currency(state.get("bundles") or [])
        try:
            from gotham.harness.tracing.hooks import report_call

            report_call(
                f"  [guidance]  MD&A {len(text):,} chars — running guidance agent "
                f"({period.period_type})"
            )
        except Exception:  # noqa: BLE001
            pass
        raw_records: Any = None
        error: Optional[str] = None

        if config.GUIDANCE_LLM_ENABLED:
            try:
                tools = build_mda_tools(text)
                system_prompt = (
                    GUIDANCE_SYSTEM_PROMPT
                    + "\n\nFILING PERIOD (the guidance covers periods AFTER this one):\n"
                    + f"  form: {state.get('form_type') or '?'}\n"
                    + f"  period_type: {period.period_type}\n"
                    + f"  period_end: {period.period_end.isoformat()}\n"
                    + f"  fiscal_year: {period.fiscal_year}\n"
                    + f"  quarter: {period.quarter}\n"
                    + f"  label: {format_period_label(period)}\n"
                )
                initial_message = (
                    f"MD&A for {state.get('company_name') or state.get('cik')} "
                    f"({state.get('ticker') or '?'}), {len(text):,} characters.\n"
                    "Locate the forward-looking guidance/outlook content, read it, "
                    "then call finalize_guidance with EVERY forward-looking item — "
                    "quantitative figures (revenue, EPS, capex, etc.) AND qualitative "
                    "directional statements (form='qualitative', no value needed, "
                    "just as_printed). Do not skip qualitative-only guidance."
                )
                result = run_agent_loop(
                    system_prompt,
                    initial_message,
                    tools,
                    ticker=str(state.get("ticker") or state.get("cik") or "?"),
                    finalize_name="finalize_guidance",
                    finalize_description=GUIDANCE_FINALIZE_DESCRIPTION,
                    chat_llm=chat_llm,
                    on_event=on_event,
                    role="guidance",
                    warn_before_cap=True,
                )
                if isinstance(result, dict):
                    raw_records = result.get("guidance")
                else:
                    # not the same as a filing without guidance
                    error = "the guidance agent ended without a result"
                    logger.warning("guidance: %s for %s", error, state.get("cik"))
            except BackgroundCancelledError:
                # The filing run ended first and cancelled this pass on purpose.
                error = "cancelled: the filing run ended first"
                logger.debug("guidance: agent pass cancelled for %s", state.get("cik"))
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "guidance: agent pass failed for %s: %s", state.get("cik"), exc
                )

        records: list[dict] = []
        issues: list[str] = []
        if raw_records:
            try:
                records, issues = normalize_guidance_records(
                    raw_records,
                    period,
                    currency,
                    max_records=config.GUIDANCE_MAX_RECORDS,
                )
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "guidance: normalization failed for %s: %s", state.get("cik"), exc
                )

        logger.info(
            "guidance: %d record(s) extracted for CIK %s (%d dropped)",
            len(records),
            state.get("cik"),
            len(issues),
        )
        return {
            **state,
            "mda_text": text,
            "guidance_records": records,
            "guidance_extract": {
                "status": "extracted" if records else ("error" if error else "empty"),
                "reported": len(raw_records) if isinstance(raw_records, list) else 0,
                "normalized": len(records),
                "dropped": len(issues),
                "drop_reasons": issues[:10],
                "currency": currency,
                "error": error,
            },
        }

    return extract_guidance_node
