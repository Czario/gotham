"""Pure state-machine for tracking Original (As-Reported) vs. Restated values.

Maintains a single MongoDB document per ``(cik, concept_id, reporting_period)``
(compatible with ``idx_unique_value``) while preserving:
  * ``value``: latest authoritative (restated) figure
  * ``as_reported``: immutable origin snapshot from the period's first primary
    SEC filing (``10-K`` / ``10-Q`` / ``20-F``)
  * ``is_restated``: True only on genuine SEC restatements / retrospective
    reclassifications (never on rounding differences or 8-K -> 10-Q preliminary
    true-ups, and separate from internal agent math repairs)
  * ``restated_info``: structured delta & provenance of the restating filing
  * ``revisions``: chronological audit trail ordered by ``(filing_date, accession)``
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from gotham.domain.forms import EARNINGS_RELEASE_FORMS
from gotham.domain.periods.fiscal import is_annual_form

_AMENDMENT_FORMS = frozenset({"10-K/A", "10-Q/A", "20-F/A", "8-K/A", "6-K/A"})
_PRELIMINARY_FORMS = EARNINGS_RELEASE_FORMS
_ACCESSION_YEAR_RX = re.compile(r"^\d{10}-(\d{2})-(\d{6})$")


def infer_observation_role(
    form_type: Optional[str],
    *,
    is_comparative: bool = False,
    is_earning_release: bool = False,
) -> str:
    ft = str(form_type or "").strip().upper()
    if is_comparative:
        return "comparative_restatement"
    if is_earning_release or ft in _PRELIMINARY_FORMS:
        return "preliminary_earnings"
    if ft in _AMENDMENT_FORMS:
        return "amendment"
    return "original_primary"


def _parse_decimals_step(dec: Any) -> Optional[float]:
    """Return half-unit rounding tolerance implied by XBRL ``decimals``."""
    if dec is None:
        return None
    s = str(dec).strip().upper()
    if not s or s in ("INF", "INFINITE"):
        return 0.0
    try:
        d = int(float(s))
    except ValueError:
        return None
    if d < 0:
        # e.g. decimals="-6" => reported in millions => half-step = 550,000
        return 0.55 * (10 ** abs(d))
    return 0.55 * (10 ** (-d))


_SPLIT_RATIOS = frozenset({2, 3, 4, 5, 6, 7, 8, 10, 12, 15, 20, 25, 30, 40, 50, 100})


def _is_sign_or_split_artifact(
    ref_val: Optional[float],
    new_val: Optional[float],
    *,
    is_comparative: bool = False,
    only_if_restated: bool = False,
) -> bool:
    """Return True when a comparative/backfill difference is a sign flip or pre-split EPS artifact."""
    if not (is_comparative or only_if_restated):
        return False
    if ref_val is None or new_val is None:
        return False
    try:
        a = float(ref_val)
        b = float(new_val)
    except (TypeError, ValueError):
        return False
    if a == 0.0 or b == 0.0:
        return False
    # 1. Pure sign-convention flip with identical magnitude (e.g. -5,477M vs +5,477M CapEx)
    if a * b < 0 and is_within_rounding_tolerance(abs(a), abs(b)):
        return True
    # 2. Pre-split vs post-split per-share artifact (e.g. 0.9135 post-20:1-split vs 18.27 pre-split)
    if min(abs(a), abs(b)) < 1000.0 and a * b > 0:
        ratio = max(abs(a), abs(b)) / min(abs(a), abs(b))
        nearest = round(ratio)
        if nearest in _SPLIT_RATIOS and abs(ratio - nearest) / nearest <= 0.003:
            return True
    return False


def is_within_rounding_tolerance(
    val_a: Optional[float],
    val_b: Optional[float],
    dec_a: Any = None,
    dec_b: Any = None,
) -> bool:
    """Return True when ``val_a`` and ``val_b`` are equal up to XBRL rounding."""
    if val_a is None or val_b is None:
        return val_a is val_b
    try:
        fa = float(val_a)
        fb = float(val_b)
    except (TypeError, ValueError):
        return val_a == val_b

    diff = abs(fa - fb)
    max_mag = max(abs(fa), abs(fb))
    base_tol = 1e-4 if max_mag < 100.0 else max(max_mag * 1e-6, 1.0)
    if diff <= base_tol:
        return True

    step_a = _parse_decimals_step(dec_a)
    step_b = _parse_decimals_step(dec_b)
    steps = [s for s in (step_a, step_b) if s is not None and s > 0]
    if steps:
        if diff <= max(steps):
            return True
    return False


def _choose_higher_precision(
    rev_a: Dict[str, Any], rev_b: Dict[str, Any]
) -> Dict[str, Any]:
    """Between two rounding-equivalent revisions, prefer finer XBRL precision."""
    step_a = _parse_decimals_step(rev_a.get("decimals"))
    step_b = _parse_decimals_step(rev_b.get("decimals"))
    if step_a is not None and step_b is not None and step_a != step_b:
        return rev_a if step_a < step_b else rev_b
    return rev_b


def _derive_sort_date(
    filing_date: Optional[str], accession_number: Optional[str]
) -> Tuple[str, str]:
    acc = str(accession_number or "").strip()
    if filing_date:
        fd = str(filing_date).strip()[:10]
        if len(fd) == 10 and fd[4] == "-" and fd[7] == "-":
            return fd, acc
    m = _ACCESSION_YEAR_RX.match(acc)
    if m:
        yy = int(m.group(1))
        yyyy = 1900 + yy if yy >= 90 else 2000 + yy
        return f"{yyyy:04d}-00-00", m.group(2)
    return "0000-00-00", acc


def _role_order(role: str) -> int:
    if role == "preliminary_earnings":
        return 0
    if role == "original_primary":
        return 1
    if role == "amendment":
        return 2
    return 3  # comparative_restatement


def _revision_sort_key_with_index(
    idx: int, rev: Dict[str, Any]
) -> Tuple[int, str, int, int]:
    """Chronological sort key:
    1. Revisions with a real date or valid SEC accession year sort by (1, date_or_year, role_rank, idx).
    2. Undated legacy/mock revisions sort by arrival index (0, '', role_rank, idx) when older,
       or after undated baseline when incoming has role >= baseline.
    """
    fd, _seq = _derive_sort_date(rev.get("filing_date"), rev.get("accession_number"))
    role_rk = _role_order(str(rev.get("role") or ""))
    if fd != "0000-00-00":
        return (1, fd, role_rk, idx)
    return (0, "0000-00-00", role_rk, idx)


def _seed_revisions_from_existing(existing_doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    stored_revs = existing_doc.get("revisions")
    if isinstance(stored_revs, list) and stored_revs:
        return [dict(r) for r in stored_revs if isinstance(r, dict)]

    if existing_doc.get("value") is None:
        return []

    role = (
        "preliminary_earnings"
        if existing_doc.get("earning_data")
        else infer_observation_role(existing_doc.get("form_type"), is_comparative=False)
    )
    seed: Dict[str, Any] = {
        "value": existing_doc.get("value"),
        "accession_number": existing_doc.get("accession_number"),
        "form_type": existing_doc.get("form_type"),
        "filing_date": existing_doc.get("filing_date"),
        "decimals": existing_doc.get("decimals"),
        "fact_id": existing_doc.get("fact_id"),
        "source": existing_doc.get("source"),
        "role": role,
    }
    return [{k: v for k, v in seed.items() if v is not None or k == "value"}]


def _snapshot_from_rev(rev: Dict[str, Any]) -> Dict[str, Any]:
    keys = (
        "value",
        "accession_number",
        "form_type",
        "filing_date",
        "decimals",
        "fact_id",
        "source",
    )
    return {k: rev[k] for k in keys if rev.get(k) is not None}


def merge_value_observation(
    existing_doc: Optional[Dict[str, Any]],
    *,
    value: float,
    form_type: Optional[str],
    accession_number: Optional[str] = None,
    filing_date: Optional[str] = None,
    decimals: Any = None,
    fact_id: Optional[str] = None,
    source: Optional[str] = None,
    is_comparative: bool = False,
    is_earning_release: bool = False,
    only_if_restated: bool = False,
) -> Dict[str, Any]:
    """Merge an incoming observation with ``existing_doc``.

    Returns a dict with:
      * ``action``: ``"insert"`` | ``"update"`` | ``"skip"``
      * ``value``: canonical top-level value to store
      * ``is_restated``: bool
      * ``as_reported``: Optional[dict]
      * ``restated_info``: Optional[dict]
      * ``revisions``: List[dict]
      * ``winning_revision``: dict (metadata of canonical ``value``)
      * ``value_changed``: bool (True if canonical ``value`` changed vs existing)
    """
    role = infer_observation_role(
        form_type, is_comparative=is_comparative, is_earning_release=is_earning_release
    )
    obs: Dict[str, Any] = {
        "value": float(value),
        "role": role,
    }
    if accession_number:
        obs["accession_number"] = accession_number
    if form_type:
        obs["form_type"] = form_type
    if filing_date:
        obs["filing_date"] = str(filing_date)[:10]
    if decimals is not None:
        obs["decimals"] = decimals
    if fact_id is not None:
        obs["fact_id"] = fact_id
    if source:
        obs["source"] = source

    # ── Case 1: Brand-new (cik, concept_id, period) slot ────────────────────
    if not existing_doc:
        if only_if_restated:
            return {"action": "skip", "is_restated": False, "value_changed": False}
        as_reported = _snapshot_from_rev(obs) if role == "original_primary" else None
        is_restated = role == "comparative_restatement"
        restated_info = (
            {
                "previous_value": None,
                "delta": None,
                "delta_pct": None,
                "restated_by_accession": accession_number,
                "restated_by_form": form_type,
                "restated_filing_date": obs.get("filing_date"),
                "restatement_type": "retrospective_reclassification",
            }
            if is_restated
            else None
        )
        return {
            "action": "insert",
            "value": obs["value"],
            "is_restated": is_restated,
            "as_reported": as_reported,
            "restated_info": restated_info,
            "revisions": [obs],
            "winning_revision": obs,
            "value_changed": True,
        }

    # ── Case 2: Existing document in MongoDB ────────────────────────────────
    revisions = _seed_revisions_from_existing(existing_doc)
    existing_val = existing_doc.get("value")
    existing_as_reported = existing_doc.get("as_reported")

    # 2a. Same accession re-run (--reload idempotency)
    matched_idx = None
    if accession_number:
        for i, r in enumerate(revisions):
            if r.get("accession_number") == accession_number:
                matched_idx = i
                break

    if matched_idx is not None:
        if only_if_restated:
            prev_r = revisions[matched_idx]
            needs_evidence_backfill = (
                bool(existing_doc.get("is_restated"))
                and not (existing_doc.get("restated_info") or {}).get("revision_type")
                and role != "original_primary"
            )
            if not needs_evidence_backfill and (
                role == "original_primary"
                or is_within_rounding_tolerance(
                    prev_r.get("value"),
                    obs["value"],
                    prev_r.get("decimals"),
                    obs.get("decimals"),
                )
                or _is_sign_or_split_artifact(
                    prev_r.get("value"),
                    obs["value"],
                    is_comparative=is_comparative,
                    only_if_restated=only_if_restated,
                )
            ):
                return {
                    "action": "skip",
                    "is_restated": bool(existing_doc.get("is_restated")),
                    "value_changed": False,
                }
        # Preserve original role if a primary filing is re-run on itself
        if (
            revisions[matched_idx].get("role") == "original_primary"
            and not is_comparative
        ):
            obs["role"] = "original_primary"
        revisions[matched_idx] = {**revisions[matched_idx], **obs}
    else:
        # Different filing observation: check if comparative/new observation is
        # merely a coarser/equal rounding of what we already have.
        ref_rev = revisions[-1] if revisions else None
        within_tol = ref_rev is not None and (
            is_within_rounding_tolerance(
                ref_rev.get("value"),
                obs["value"],
                ref_rev.get("decimals"),
                obs.get("decimals"),
            )
            or _is_sign_or_split_artifact(
                ref_rev.get("value"),
                obs["value"],
                is_comparative=is_comparative,
                only_if_restated=only_if_restated,
            )
        )
        if within_tol:
            # Comparative column agrees with stored value (up to rounding):
            # never mark restated and never degrade precision!
            if is_comparative:
                return {
                    "action": "skip",
                    "value": existing_val,
                    "is_restated": bool(existing_doc.get("is_restated")),
                    "as_reported": existing_as_reported,
                    "restated_info": existing_doc.get("restated_info"),
                    "revisions": revisions,
                    "winning_revision": ref_rev,
                    "value_changed": False,
                }
            if only_if_restated:
                return {
                    "action": "skip",
                    "value": existing_val,
                    "is_restated": bool(existing_doc.get("is_restated")),
                    "as_reported": existing_as_reported,
                    "restated_info": existing_doc.get("restated_info"),
                    "revisions": revisions,
                    "winning_revision": ref_rev,
                    "value_changed": False,
                }
            # Formal 10-Q/10-K arriving after preliminary 8-K (or legacy row lacking as_reported)
            if role == "original_primary":
                if len(revisions) == 1 and revisions[0].get("accession_number") is None:
                    revisions[0] = obs
                else:
                    revisions.append(obs)
            elif (
                role == "preliminary_earnings"
                and ref_rev
                and ref_rev.get("role") != "preliminary_earnings"
            ):
                revisions.append(obs)
            else:
                revisions[-1] = _choose_higher_precision(ref_rev, obs)
        else:
            # Material value difference across distinct filings!
            if (
                len(revisions) == 1
                and revisions[0].get("accession_number") is None
                and role == "original_primary"
            ):
                revisions[0] = obs
            else:
                revisions.append(obs)

    revisions = [
        r
        for _, r in sorted(
            enumerate(revisions),
            key=lambda pair: _revision_sort_key_with_index(pair[0], pair[1]),
        )
    ]

    # Deduplicate consecutive identical-value comparative observations to keep revisions compact
    compact_revs: List[Dict[str, Any]] = []
    for r in revisions:
        if (
            compact_revs
            and r.get("role") == "comparative_restatement"
            and compact_revs[-1].get("role") == "comparative_restatement"
            and is_within_rounding_tolerance(
                compact_revs[-1].get("value"),
                r.get("value"),
                compact_revs[-1].get("decimals"),
                r.get("decimals"),
            )
        ):
            continue
        compact_revs.append(r)
    revisions = compact_revs

    # Determine ``as_reported``: earliest ``original_primary`` observation
    primary_revs = [r for r in revisions if r.get("role") == "original_primary"]
    if primary_revs:
        as_reported = _snapshot_from_rev(primary_revs[0])
    elif (
        isinstance(existing_as_reported, dict)
        and existing_as_reported.get("value") is not None
    ):
        as_reported = existing_as_reported
    else:
        non_comp = [
            r
            for r in revisions
            if r.get("role") not in ("comparative_restatement", "preliminary_earnings")
        ]
        as_reported = _snapshot_from_rev(non_comp[0]) if non_comp else None

    # Determine canonical ``winning_revision``: latest non-preliminary revision (if any exists),
    # otherwise latest preliminary revision.
    formal_revs = [r for r in revisions if r.get("role") != "preliminary_earnings"]
    winning = formal_revs[-1] if formal_revs else revisions[-1]

    # Precision protection: if winning is a comparative observation that is within
    # rounding tolerance of the immediately preceding formal observation, keep finer precision.
    if winning.get("role") == "comparative_restatement" and len(formal_revs) >= 2:
        prev_formal = formal_revs[-2]
        if is_within_rounding_tolerance(
            prev_formal.get("value"),
            winning.get("value"),
            prev_formal.get("decimals"),
            winning.get("decimals"),
        ):
            winning = _choose_higher_precision(prev_formal, winning)

    canonical_value = float(winning["value"])

    # Determine ``is_restated`` and ``restated_info``
    is_restated = False
    restated_info = None
    if as_reported is not None and as_reported.get("value") is not None:
        orig_val = float(as_reported["value"])
        if winning.get("accession_number") != as_reported.get(
            "accession_number"
        ) and not is_within_rounding_tolerance(
            orig_val,
            canonical_value,
            as_reported.get("decimals"),
            winning.get("decimals"),
        ):
            is_restated = True
            delta = canonical_value - orig_val
            delta_pct = (delta / abs(orig_val)) if orig_val != 0 else None
            r_type = (
                "amendment"
                if winning.get("role") == "amendment"
                else "comparative_period"
            )
            restated_info = {
                "previous_value": orig_val,
                "delta": delta,
                "delta_pct": round(delta_pct, 6) if delta_pct is not None else None,
                "restated_by_accession": winning.get("accession_number"),
                "restated_by_form": winning.get("form_type"),
                "restated_filing_date": winning.get("filing_date"),
                "restatement_type": r_type,
            }
    elif len(formal_revs) >= 2:
        first_v = float(formal_revs[0]["value"])
        if not is_within_rounding_tolerance(
            first_v,
            canonical_value,
            formal_revs[0].get("decimals"),
            winning.get("decimals"),
        ):
            is_restated = True
            delta = canonical_value - first_v
            delta_pct = (delta / abs(first_v)) if first_v != 0 else None
            restated_info = {
                "previous_value": first_v,
                "delta": delta,
                "delta_pct": round(delta_pct, 6) if delta_pct is not None else None,
                "restated_by_accession": winning.get("accession_number"),
                "restated_by_form": winning.get("form_type"),
                "restated_filing_date": winning.get("filing_date"),
                "restatement_type": "comparative_period",
            }
    elif (
        existing_doc.get("is_restated")
        and as_reported is None
        and winning.get("role") == "comparative_restatement"
    ):
        is_restated = True
        restated_info = existing_doc.get("restated_info")

    val_changed = not is_within_rounding_tolerance(existing_val, canonical_value)
    if only_if_restated:
        prev_was_restated = bool(existing_doc.get("is_restated"))
        if not is_restated:
            return {
                "action": "skip",
                "value": existing_val,
                "is_restated": False,
                "as_reported": as_reported,
                "restated_info": None,
                "revisions": revisions,
                "winning_revision": winning,
                "value_changed": False,
            }
        has_evidence = bool(
            (existing_doc.get("restated_info") or {}).get("revision_type")
        )
        if (
            prev_was_restated
            and not val_changed
            and existing_doc.get("as_reported") == as_reported
            and has_evidence
        ):
            return {
                "action": "skip",
                "value": canonical_value,
                "is_restated": True,
                "as_reported": as_reported,
                "restated_info": restated_info,
                "revisions": revisions,
                "winning_revision": winning,
                "value_changed": False,
            }

    return {
        "action": "update",
        "value": canonical_value,
        "is_restated": is_restated,
        "as_reported": as_reported,
        "restated_info": restated_info,
        "revisions": revisions,
        "winning_revision": winning,
        "value_changed": val_changed,
    }
