"""Opening and closing balance lines of a statement (D-211).

A cash flow statement shows the cash tag twice: once with the period-start
label ("Cash at beginning of period") and once with the period-end label. Both
lines use the same tag, so the period-start line is told apart only by the
preferred label role of its presentation arc. Its number is the balance at the
end of the previous period, which the parsed fact for the tag is not.

Pure rules, no I/O.
"""

from __future__ import annotations

import re
from typing import Optional

__all__ = ["beginning_label", "is_period_start_role"]

_END_WORDS = re.compile(
    r"\b(?:end|ending|close|closing)(?:\s+(?:of|at))?\s+(?:the\s+)?"
    r"(?:period|year|quarter|balances?)\b",
    re.IGNORECASE,
)


def is_period_start_role(role: Optional[str]) -> bool:
    """Whether a preferred label role marks the opening balance line."""
    return bool(role) and str(role).lower().endswith("periodstartlabel")


def beginning_label(ending_label: Optional[str]) -> str:
    """The opening balance line's label, written from the closing line's."""
    label = (ending_label or "Cash").strip()
    if _END_WORDS.search(label):
        return _END_WORDS.sub("beginning of period", label, count=1)
    if re.search(r"\b(?:beginning|opening)\b", label, re.IGNORECASE):
        return label
    return f"{label}, beginning of period"
