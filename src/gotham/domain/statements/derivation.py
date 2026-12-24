"""Derivation records (D-134, D-224).

A value this system computes rather than reads from the filing (a quarter
de-accumulated from year-to-date figures, Q4 = annual − Q1 − Q2 − Q3) is
stored with a ``derived`` record naming the method and every input, so it can
be traced back.

Evidence of one input is ``{"fact_id": ...}`` (read from a filing cell),
``{"derived": {...}}`` (itself computed), ``{"not_reported": True}`` (a loaded
filing has no such line, so it counts as zero) or ``{"reported": True}`` (any
other stored value). ``instant`` marks a balance on a date: it is never
subtracted.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional


def evidence_of(doc: Mapping[str, Any] | None) -> Optional[dict[str, Any]]:
    """The gate evidence a stored value or statement item carries, or ``None``."""
    if not isinstance(doc, Mapping):
        return None
    sign = doc.get("sec_html_sign")
    if isinstance(sign, Mapping) and sign.get("fact_id"):
        evidence: dict[str, Any] = {"fact_id": str(sign["fact_id"])}
        if sign.get("instant"):
            evidence["instant"] = True
        return evidence
    derived = doc.get("derived")
    if is_derivation(derived):
        return {"derived": dict(derived)}  # type: ignore[arg-type]
    # "sec_verification" is how rows stored before D-224 carry ``instant``
    info = doc.get("sign_info") or doc.get("sec_verification")
    evidence = {"reported": True}
    if isinstance(info, Mapping) and info.get("instant"):
        evidence["instant"] = True
    return evidence


def is_derivation(derived: Any) -> bool:
    """True when *derived* names a method and lists its inputs."""
    if not isinstance(derived, Mapping) or not derived.get("method"):
        return False
    inputs = derived.get("inputs")
    return isinstance(inputs, list) and bool(inputs)


def derivation(method: str, inputs: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The ``derived`` record for a value: the method and every input.

    Each input has ``evidence`` (from :func:`evidence_of`) and, for tracing,
    the ``value`` used and where it came from. Nothing here can refuse a value.
    """
    return {"method": method, "inputs": [dict(i) for i in inputs]}


def replaced_before(evidence: Any) -> float:
    """What the lines a quarter's line replaced had in the quarters before (D-327).

    A line that took over others in the middle of a year has their earlier quarters in
    its year-to-date figures, but in no quarter of its own (D-311). Whoever subtracts the
    quarters from such a figure subtracts this as well.
    """
    derived = evidence.get("derived") if isinstance(evidence, Mapping) else None
    if not is_derivation(derived):
        return 0.0
    return sum(
        float(i.get("value") or 0.0)
        for i in derived["inputs"]  # type: ignore[index]
        if (i.get("evidence") or {}).get("line_replaced")
    )


NOT_REPORTED: Mapping[str, Any] = {"not_reported": True}


def is_balance(evidence: Any) -> bool:
    """True when *evidence* is of a balance on a date, not an amount for a period."""
    if not isinstance(evidence, Mapping):
        return False
    if evidence.get("instant"):
        return True
    derived = evidence.get("derived")
    carried = ("as_reported", "annual_balance")
    if not isinstance(derived, Mapping) or derived.get("method") not in carried:
        return False
    return any(is_balance(i.get("evidence")) for i in derived.get("inputs") or [])
