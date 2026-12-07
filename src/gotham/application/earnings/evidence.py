"""Deterministic check of the extraction agent's cited evidence (SEC-1b, D-98).

The agent reports, per value, the line range it read the value from
(``__evidence__``: ``{"lines": [start, end]}``, 1-based like ``read_lines``).
A value read from the filing must be printed there: the cited lines (plus a
small slack for wrapped rows) must contain the number in one of its usual
printed forms (``1234``, ``1,234``, decimals, parentheses for negatives).
This catches a model that cites lines it did not read, or invents a value.

The parser has already applied the declared scale to the values (``1,234``
"in millions" arrives as ``1234000000``), so the value is also tried divided
by each scale multiplier.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional, Sequence

#: Lines around the cited range that still count (wrapped table rows).
LINE_SLACK = 2

#: Scales the parser may have applied (same as ``domain.earnings.scale``).
_SCALE_DIVISORS = (1, 1_000, 1_000_000, 1_000_000_000)


def _decimal(value: Any) -> Optional[Decimal]:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip().replace(",", "").replace("$", "")
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    try:
        number = abs(Decimal(text))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _printed_forms(number: Decimal) -> set[str]:
    normalized = number.normalize()
    if normalized == normalized.to_integral():
        whole = int(normalized)
        return {f"{whole:,}", str(whole)}
    text = format(normalized, "f")
    whole, frac = text.split(".")
    return {f"{int(whole):,}.{frac}", text}


def value_in_cited_lines(
    value: Any, document_lines: Sequence[str], lines: Any
) -> Optional[bool]:
    """True/False when *value* is/is not printed in the cited *lines* of
    *document_lines*; None when it cannot be checked (no numeric value, a
    zero, or no valid line range)."""
    number = _decimal(value)
    if number is None or number == 0:
        return None
    if not (isinstance(lines, (list, tuple)) and len(lines) == 2):
        return None
    try:
        start, end = int(lines[0]), int(lines[1])
    except (TypeError, ValueError):
        return None
    if start < 1 or end < start:
        return None
    window = "\n".join(
        document_lines[max(0, start - 1 - LINE_SLACK) : end + LINE_SLACK]
    )
    forms: set[str] = set()
    for divisor in _SCALE_DIVISORS:
        printed = number / divisor
        if printed >= Decimal("0.001") or divisor == 1:
            forms |= _printed_forms(printed)
    for form in forms:
        pattern = r"(?<![\d,.])" + re.escape(form) + r"(?!\d|[.,]\d)"
        if re.search(pattern, window):
            return True
    return False


__all__ = ["LINE_SLACK", "value_in_cited_lines"]
