"""Pure state-machine for tracking Original (As-Reported) vs. Revised values.

Maintains a single MongoDB document per ``(cik, concept_id, reporting_period)``
(compatible with ``idx_unique_value``) while preserving:
  * ``value``: latest authoritative (revised) figure
  * ``as_reported``: immutable origin snapshot from the period's first primary
    SEC filing (``10-K`` / ``10-Q`` / ``20-F``)
  * ``is_revised``: True only on genuine SEC revisions / retrospective
    reclassifications (never on rounding differences or 8-K -> 10-Q preliminary
    true-ups, and separate from internal agent math repairs)
  * ``revised_info``: structured delta & provenance of the revising filing
  * ``revisions``: chronological audit trail ordered by ``(filing_date, accession)``
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from gotham.domain.forms import EARNINGS_RELEASE_FORMS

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
        return "comparative_revision"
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


def _is_sign_artifact(
    ref_val: Optional[float],
    new_val: Optional[float],
    *,
    is_comparative: bool = False,
    only_if_revised: bool = False,
) -> bool:
    """Return True when a comparative/backfill difference is only a sign flip.

    A per-share value changed by a split ratio is no artifact: the later filing
    reports it split-adjusted, and it is kept as a revision (D-153).
    """
    if not (is_comparative or only_if_revised):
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
    # Pure sign-convention flip with identical magnitude (e.g. -5,477M vs +5,477M CapEx)
    return a * b < 0 and is_within_rounding_tolerance(abs(a), abs(b))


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
    return 3  # comparative_revision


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
        "reported_concept": existing_doc.get("reported_concept"),
        "reported_label": existing_doc.get("reported_label"),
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
        "reported_concept",
        "reported_label",
    )
    return {k: rev[k] for k in keys if rev.get(k) is not None}


def _keep_known_reason(
    new_info: Optional[Dict[str, Any]], old_info: Any
) -> Optional[Dict[str, Any]]:
    """Carry the stored reason (category, evidence, admin edits) onto a rebuilt
    ``revised_info`` when it still describes the same revision (D-150)."""
    if not isinstance(new_info, dict) or not isinstance(old_info, dict):
        return new_info
    if new_info is old_info:
        return new_info
    same_filing = new_info.get("revised_by_accession") == old_info.get(
        "revised_by_accession"
    )
    if not same_filing or not is_within_rounding_tolerance(
        new_info.get("previous_value"), old_info.get("previous_value")
    ):
        return new_info
    return {**old_info, **new_info}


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
    only_if_revised: bool = False,
    fill_missing: bool = False,
    reported: Optional[Dict[str, Any]] = None,
    sign_is_printed: bool = False,
) -> Dict[str, Any]:
    """Merge an incoming observation with ``existing_doc``.

    ``fill_missing`` lets a comparative column write a period that holds no value
    (D-216, D-229). No filing reported that period originally, so it has no
    ``as_reported`` figure; the later filing's figure is stored as a revision.

    ``value`` is in the sign convention of the stored value (``in_stored_sign``): a
    figure that still has the other sign changed from a gain to a loss, or back.

    ``reported`` is the tag and label this filing gave the figure under (D-237).

    ``sign_is_printed`` says the sign was read from the page: when the same filing is
    read again, it replaces the sign stored from that filing before (D-321).

    Returns a dict with:
      * ``action``: ``"insert"`` | ``"update"`` | ``"skip"``
      * ``value``: canonical top-level value to store
      * ``is_revised``: bool
      * ``as_reported``: Optional[dict]
      * ``revised_info``: Optional[dict]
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
    obs.update(reported or {})

    # ── Case 1: Brand-new (cik, concept_id, period) slot ────────────────────
    if not existing_doc:
        fills = fill_missing and is_comparative
        if only_if_revised and not fills:
            return {"action": "skip", "is_revised": False, "value_changed": False}
        as_reported = _snapshot_from_rev(obs) if role == "original_primary" else None
        is_revised = role == "comparative_revision"
        revised_info = (
            {
                "previous_value": None,
                "delta": None,
                "delta_pct": None,
                "revised_by_accession": accession_number,
                "revised_by_form": form_type,
                "revised_filing_date": obs.get("filing_date"),
                "revision_source": "reported_later"
                if fills
                else "retrospective_reclassification",
            }
            if is_revised
            else None
        )
        return {
            "action": "insert",
            "value": obs["value"],
            "is_revised": is_revised,
            "as_reported": as_reported,
            "revised_info": revised_info,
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
        if only_if_revised:
            prev_r = revisions[matched_idx]
            needs_evidence_backfill = (
                bool(existing_doc.get("is_revised"))
                and not (existing_doc.get("revised_info") or {}).get("revision_type")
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
                or (
                    not sign_is_printed
                    and _is_sign_artifact(
                        prev_r.get("value"),
                        obs["value"],
                        is_comparative=is_comparative,
                        only_if_revised=only_if_revised,
                    )
                )
            ):
                return {
                    "action": "skip",
                    "is_revised": bool(existing_doc.get("is_revised")),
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
            or _is_sign_artifact(
                ref_rev.get("value"),
                obs["value"],
                is_comparative=is_comparative,
                only_if_revised=only_if_revised,
            )
        )
        if within_tol:
            # Comparative column agrees with stored value (up to rounding):
            # never mark revised and never degrade precision!
            if is_comparative:
                return {
                    "action": "skip",
                    "value": existing_val,
                    "is_revised": bool(existing_doc.get("is_revised")),
                    "as_reported": existing_as_reported,
                    "revised_info": existing_doc.get("revised_info"),
                    "revisions": revisions,
                    "winning_revision": ref_rev,
                    "value_changed": False,
                }
            if only_if_revised:
                return {
                    "action": "skip",
                    "value": existing_val,
                    "is_revised": bool(existing_doc.get("is_revised")),
                    "as_reported": existing_as_reported,
                    "revised_info": existing_doc.get("revised_info"),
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
            and r.get("role") == "comparative_revision"
            and compact_revs[-1].get("role") == "comparative_revision"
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
            if r.get("role") not in ("comparative_revision", "preliminary_earnings")
        ]
        as_reported = _snapshot_from_rev(non_comp[0]) if non_comp else None

    # Determine canonical ``winning_revision``: latest non-preliminary revision (if any exists),
    # otherwise latest preliminary revision.
    formal_revs = [r for r in revisions if r.get("role") != "preliminary_earnings"]
    winning = formal_revs[-1] if formal_revs else revisions[-1]

    # Precision protection: if winning is a comparative observation that is within
    # rounding tolerance of the immediately preceding formal observation, keep finer precision.
    if winning.get("role") == "comparative_revision" and len(formal_revs) >= 2:
        prev_formal = formal_revs[-2]
        if is_within_rounding_tolerance(
            prev_formal.get("value"),
            winning.get("value"),
            prev_formal.get("decimals"),
            winning.get("decimals"),
        ):
            winning = _choose_higher_precision(prev_formal, winning)

    canonical_value = float(winning["value"])

    # Determine ``is_revised`` and ``revised_info``
    is_revised = False
    revised_info = None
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
            is_revised = True
            delta = canonical_value - orig_val
            delta_pct = (delta / abs(orig_val)) if orig_val != 0 else None
            r_type = (
                "amendment"
                if winning.get("role") == "amendment"
                else "comparative_period"
            )
            revised_info = {
                "previous_value": orig_val,
                "delta": delta,
                "delta_pct": round(delta_pct, 6) if delta_pct is not None else None,
                "revised_by_accession": winning.get("accession_number"),
                "revised_by_form": winning.get("form_type"),
                "revised_filing_date": winning.get("filing_date"),
                "revision_source": r_type,
            }
    elif len(formal_revs) >= 2:
        first_v = float(formal_revs[0]["value"])
        if not is_within_rounding_tolerance(
            first_v,
            canonical_value,
            formal_revs[0].get("decimals"),
            winning.get("decimals"),
        ):
            is_revised = True
            delta = canonical_value - first_v
            delta_pct = (delta / abs(first_v)) if first_v != 0 else None
            revised_info = {
                "previous_value": first_v,
                "delta": delta,
                "delta_pct": round(delta_pct, 6) if delta_pct is not None else None,
                "revised_by_accession": winning.get("accession_number"),
                "revised_by_form": winning.get("form_type"),
                "revised_filing_date": winning.get("filing_date"),
                "revision_source": "comparative_period",
            }
        elif all(r.get("role") == "comparative_revision" for r in formal_revs):
            # back to the first figure, but no filing ever reported it for its
            # own period: still a figure that came later (D-229)
            is_revised = True
            revised_info = {
                "previous_value": None,
                "delta": None,
                "delta_pct": None,
                "revised_by_accession": formal_revs[0].get("accession_number"),
                "revised_by_form": formal_revs[0].get("form_type"),
                "revised_filing_date": formal_revs[0].get("filing_date"),
                "revision_source": "reported_later",
            }
    elif (
        existing_doc.get("is_revised")
        and as_reported is None
        and winning.get("role") == "comparative_revision"
    ):
        is_revised = True
        revised_info = existing_doc.get("revised_info")

    revised_info = _keep_known_reason(revised_info, existing_doc.get("revised_info"))

    val_changed = not is_within_rounding_tolerance(existing_val, canonical_value)
    if only_if_revised:
        prev_was_revised = bool(existing_doc.get("is_revised"))
        # a later filing that goes back to the original figure clears the revision
        went_back = prev_was_revised and val_changed
        if not is_revised and not went_back:
            return {
                "action": "skip",
                "value": existing_val,
                "is_revised": False,
                "as_reported": as_reported,
                "revised_info": None,
                "revisions": revisions,
                "winning_revision": winning,
                "value_changed": False,
            }
        has_evidence = bool(
            (existing_doc.get("revised_info") or {}).get("revision_type")
        )
        if (
            prev_was_revised
            and not val_changed
            and existing_doc.get("as_reported") == as_reported
            and has_evidence
        ):
            return {
                "action": "skip",
                "value": canonical_value,
                "is_revised": True,
                "as_reported": as_reported,
                "revised_info": revised_info,
                "revisions": revisions,
                "winning_revision": winning,
                "value_changed": False,
            }

    return {
        "action": "update",
        "value": canonical_value,
        "is_revised": is_revised,
        "as_reported": as_reported,
        "revised_info": revised_info,
        "revisions": revisions,
        "winning_revision": winning,
        "value_changed": val_changed,
    }
