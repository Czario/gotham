"""Verified derivation (D6, D-134).

A value this system computes rather than reads from the filing (a quarter
de-accumulated from year-to-date figures, Q4 = annual − Q1 − Q2 − Q3) may be
written only when every input it is computed from passed the SEC gate. It is
stored with a ``derived`` record naming the method and every input with that
input's own evidence, so the value can be traced back to filing cells.

Evidence of one input is either

* ``{"fact_id": ...}``: the input carries ``sec_html_sign`` (it matched a
  filing cell), or
* ``{"derived": {...}}``: the input is itself a verified derivation, or
* ``{"not_reported": True}``: a loaded filing for that quarter has no such
  line, so it counts as zero, or
* ``{"unverified": True}`` (D-170): the input was saved although the gate
  could not match it to a filing cell (``sec_verification.status``). A value
  derived from it is still written; its ``derived`` record names that input,
  and :func:`derivation_is_unverified` tells such a value apart.

``instant`` on a ``fact_id`` evidence marks a balance on a date: it is never
subtracted.

Anything else, including an input with no evidence, makes the derived value
unverified, and it is withheld.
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
    if is_verified_derivation(derived):
        return {"derived": dict(derived)}  # type: ignore[arg-type]
    marker = doc.get("sec_verification")
    if isinstance(marker, Mapping) and marker.get("status") == "unverified":
        unverified: dict[str, Any] = {"unverified": True}
        if marker.get("instant"):
            unverified["instant"] = True
        return unverified
    return None


def _evidence_ok(evidence: Any) -> bool:
    if not isinstance(evidence, Mapping):
        return False
    if (
        evidence.get("fact_id")
        or evidence.get("not_reported")
        or evidence.get("unverified")
    ):
        return True
    return is_verified_derivation(evidence.get("derived"))


def derivation_is_unverified(derived: Any) -> bool:
    """True when any input of *derived*, at any depth, was saved unverified."""
    if not isinstance(derived, Mapping):
        return False
    for i in derived.get("inputs") or []:
        evidence = i.get("evidence") if isinstance(i, Mapping) else None
        if not isinstance(evidence, Mapping):
            continue
        if evidence.get("unverified") or derivation_is_unverified(
            evidence.get("derived")
        ):
            return True
    return False


def is_verified_derivation(derived: Any) -> bool:
    """True when *derived* names a method and every input has evidence."""
    if not isinstance(derived, Mapping) or not derived.get("method"):
        return False
    inputs = derived.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        return False
    return all(
        isinstance(i, Mapping) and _evidence_ok(i.get("evidence")) for i in inputs
    )


def derivation(
    method: str, inputs: Iterable[Mapping[str, Any]]
) -> Optional[dict[str, Any]]:
    """The ``derived`` record for a value, or ``None`` when any input is unverified.

    Each input is a mapping with at least ``evidence`` (from :func:`evidence_of`)
    and, for tracing, the ``value`` used and where it came from (``fiscal_year``,
    ``quarter``, ``role``).
    """
    listed = [dict(i) for i in inputs]
    record = {"method": method, "inputs": listed}
    return record if is_verified_derivation(record) else None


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
