"""Comparative period validation & restatement sanity guards for filings_agent.

Before comparative prior-period slices on a ``StatementBundle`` are allowed to
update historical rows in MongoDB, each slice is checked for basic accounting
sanity (e.g. ``Assets == LiabilitiesAndStockholdersEquity`` when both are
present).  A corrupt comparative slice is filtered out and logged as a
non-blocking warning so a malformed XBRL comparative context can never overwrite
valid historical figures, while never blocking the primary period's write.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Tuple

logger = logging.getLogger(__name__)


def validate_comparative_slice(
    statement_type: str,
    comp_slice: Dict[str, Any],
) -> Tuple[bool, List[str]]:
    """Return ``(is_valid, reasons)`` for a comparative period slice."""
    reasons: List[str] = []
    concepts = comp_slice.get("concepts") or []
    by_c = {
        str(c.get("concept") or ""): float(c["value"])
        for c in concepts
        if isinstance(c, dict) and c.get("concept") and c.get("value") is not None
    }

    if statement_type == "balancesheet":
        assets = by_c.get("us-gaap:Assets")
        l_and_e = by_c.get("us-gaap:LiabilitiesAndStockholdersEquity")
        if assets is not None and l_and_e is not None and abs(assets) > 0:
            rel_err = abs(assets - l_and_e) / abs(assets)
            if rel_err > 0.02:
                reasons.append(
                    f"comparative balance sheet imbalance: Assets={assets:,.0f} vs "
                    f"LiabilitiesAndStockholdersEquity={l_and_e:,.0f} ({rel_err:.1%})"
                )

    return (len(reasons) == 0, reasons)


def filter_valid_comparative_slices(bundles: List[Any]) -> List[Dict[str, Any]]:
    """Filter invalid comparative slices in-place on ``bundles`` and return warnings."""
    warnings: List[Dict[str, Any]] = []
    for bundle in bundles or []:
        st = getattr(bundle, "statement_type", "") or ""
        comp_periods = getattr(bundle, "comparative_periods", None) or []
        if not comp_periods:
            continue
        valid_slices: List[Dict[str, Any]] = []
        for sl in comp_periods:
            ok, reasons = validate_comparative_slice(st, sl)
            if ok:
                valid_slices.append(sl)
            else:
                rp = sl.get("reporting_period") or {}
                msg = (
                    f"Dropped corrupt comparative slice FY{rp.get('fiscal_year')} "
                    f"{'Q' + str(rp['quarter']) if rp.get('quarter') else 'Annual'} "
                    f"on {st}: {'; '.join(reasons)}"
                )
                logger.warning(msg)
                warnings.append(
                    {
                        "type": "comparative_slice_dropped",
                        "severity": "low",
                        "statement_type": st,
                        "message": msg,
                    }
                )
        bundle.comparative_periods = valid_slices
    return warnings
