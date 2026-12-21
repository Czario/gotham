"""Skeptical LLM verifier for concept-to-concept alias merges.

Called only when a proposed merge between two XBRL concepts is not already
proven by matching non-zero comparative figures (for example, two different
official taxonomy tags or a custom tag mapped onto a stored line). Default
verdict is ``DIFFERENT`` — a merge is approved only on ``same_line=True`` with
``confidence="high"``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Mapping, Optional

from gotham.harness.models.llm_json import parse_llm_json

logger = logging.getLogger(__name__)

__all__ = ["verify_concept_equivalence"]


def _fmt_figures(figures: Optional[Mapping[Any, float]]) -> dict[str, float]:
    if not figures:
        return {}
    return {
        str(k): float(v) for k, v in sorted(figures.items(), key=lambda kv: str(kv[0]))
    }


def verify_concept_equivalence(
    llm: Any,
    *,
    statement_type: str,
    incoming_concept: str,
    incoming_label: Optional[str],
    stored_concept: str,
    stored_label: Optional[str],
    incoming_figures: Optional[Mapping[Any, float]] = None,
    stored_figures: Optional[Mapping[Any, float]] = None,
) -> tuple[bool, str]:
    """Ask the LLM whether two concepts are strictly the same financial line item.

    Returns ``(approved, reason)``. Fails closed (``False``) whenever the LLM is
    unavailable, returns invalid JSON, or does not report ``confidence="high"``.
    """
    if llm is None:
        return (False, "no verifier LLM available")

    payload = {
        "statement_type": statement_type or "unknown",
        "incoming": {
            "concept": incoming_concept,
            "label": incoming_label or "",
            "figures": _fmt_figures(incoming_figures),
        },
        "stored": {
            "concept": stored_concept,
            "label": stored_label or "",
            "figures": _fmt_figures(stored_figures),
        },
    }
    prompt = (
        "You are a strict CPA reviewing whether an incoming XBRL financial statement line "
        "is the EXACT SAME economic line item as an existing stored row (only re-tagged or "
        "renamed), OR a DIFFERENT financial line item that must stay on its own row.\n\n"
        f"{json.dumps(payload, indent=2)}\n\n"
        "Rules:\n"
        "- DEFAULT answer is same_line=false. When in doubt, keep them separate.\n"
        "- Two different official US-GAAP/IFRS concepts (e.g. debt proceeds vs common stock "
        "proceeds, business acquisitions vs PP&E capex, accounts payable vs accrued liabilities, "
        "operating lease vs finance lease, realized vs unrealized gains) are DIFFERENT lines "
        "even if their labels share many words.\n"
        "- Only return same_line=true with confidence='high' if both tags measure the exact "
        "same economic line item for the same company.\n"
        'Return ONLY JSON: {"same_line": true | false, "confidence": "high" | "medium" | "low", '
        '"reason": "<one short sentence>"}'
    )
    try:
        raw = llm.invoke(prompt)
        text = raw if isinstance(raw, str) else str(getattr(raw, "content", raw))
        parsed = parse_llm_json(text, fences="regex", object_slice="none")
    except Exception as exc:  # noqa: BLE001 — fail closed on verifier error
        logger.debug("concept equivalence verifier unavailable: %s", exc)
        return (False, f"verifier unavailable: {exc}")

    if not isinstance(parsed, dict):
        return (False, "verifier returned non-JSON response")
    same_line = parsed.get("same_line") is True
    confidence = str(parsed.get("confidence") or "").lower()
    reason = str(parsed.get("reason") or "").strip() or "no reason given"
    if same_line and confidence == "high":
        return (True, reason)
    return (
        False,
        f"{reason} (same_line={same_line}, confidence={confidence or 'none'})",
    )
