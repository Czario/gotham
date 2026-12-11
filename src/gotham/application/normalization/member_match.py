"""Ask the LLM whether a new breakdown member is an existing row renamed (D-212).

A filer may rename a member between filings (``us-gaap:GovernmentMember`` becomes
``x:GovernmentOperatingSegmentMember``, label "Government" becomes "Government
Operating"). The member name and label checks cannot see that; the LLM is asked
only when both have failed, and only about rows of the same line item and grouping
that this filing does not also report. A row is reused only on a clear yes.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional, Sequence

from gotham.harness.models.llm_json import parse_llm_json

logger = logging.getLogger(__name__)

__all__ = ["pick_same_member"]


def _axis(signature: Optional[str]) -> str:
    return str(signature or "").split("=", 1)[0]


def pick_same_member(
    llm: Any,
    *,
    parent_label: Optional[str],
    member: str,
    label: Optional[str],
    signature: Optional[str],
    candidates: Sequence[dict],
) -> Optional[dict]:
    """The candidate row that is the same breakdown line as ``member``, or None."""
    if llm is None or not candidates:
        return None
    rows = [
        {
            "index": i,
            "member": str(c.get("concept") or ""),
            "label": c.get("label"),
            "axis": _axis(c.get("dimension_signature")),
        }
        for i, c in enumerate(candidates)
    ]
    prompt = (
        "You map XBRL breakdown rows of ONE company's financial statement.\n"
        f"Line item: {parent_label or 'unknown'}\n"
        "A new filing reports this breakdown member:\n"
        f"{json.dumps({'member': member, 'label': label, 'axis': _axis(signature)})}\n"
        "Rows already stored under the same line item (from earlier filings):\n"
        f"{json.dumps(rows)}\n\n"
        "Is the new member the SAME breakdown line as one stored row, only renamed or "
        "re-tagged (e.g. us-gaap:GovernmentMember vs x:GovernmentOperatingSegmentMember, "
        "'Government' vs 'Government Operating')? Different customers, products, "
        "regions or plans are NOT the same. When unsure, answer null.\n"
        'Return ONLY JSON: {"index": <stored row index or null>, '
        '"confidence": "high" | "low"}'
    )
    try:
        raw = llm.invoke(prompt)
        text = raw if isinstance(raw, str) else str(getattr(raw, "content", raw))
        parsed = parse_llm_json(text, fences="regex", object_slice="none")
    except Exception as exc:  # noqa: BLE001 - no answer means no match
        logger.debug("member match LLM unavailable: %s", exc)
        return None
    if not isinstance(parsed, dict):
        return None
    index = parsed.get("index")
    if str(parsed.get("confidence") or "").lower() != "high":
        return None
    if isinstance(index, bool) or not isinstance(index, int):
        return None
    if not 0 <= index < len(candidates):
        return None
    return candidates[index]
