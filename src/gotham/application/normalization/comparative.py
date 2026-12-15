"""Classify and group comparative prior-period XBRL facts from a statement."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from gotham.domain.periods.fiscal import (
    FiscalYearCalculator,
    PeriodParser,
    is_annual_form,
)

logger = logging.getLogger(__name__)


def _parse_ymd(val: Any) -> Optional[datetime]:
    if isinstance(val, datetime):
        return datetime(val.year, val.month, val.day)
    if not val:
        return None
    s = str(val).strip()[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return None


def _resolve_fye_params(
    company_doc: Optional[Dict[str, Any]],
    primary_reporting_period: Optional[Dict[str, Any]],
    form_type: Optional[str],
) -> Tuple[str, Optional[Any], str]:
    corp = (company_doc or {}).get("corporate_info") or {}
    fye = (
        corp.get("fiscal_year_end")
        or (company_doc or {}).get("fiscal_year_end")
        or (primary_reporting_period or {}).get("fiscal_year_end_code")
    )
    if fye:
        s = str(fye).replace("-", "").replace("/", "").strip()
        if len(s) == 4 and s.isdigit():
            fye_code = s
        else:
            fye_code = "1231"
    else:
        p_dt = _parse_ymd(
            (primary_reporting_period or {}).get("period_date")
            or (primary_reporting_period or {}).get("end_date")
        )
        if p_dt and is_annual_form(form_type):
            fye_code = f"{p_dt.month:02d}{p_dt.day:02d}"
        else:
            fye_code = "1231"

    weekday = corp.get("fiscal_year_end_weekday") or (company_doc or {}).get(
        "fiscal_year_end_weekday"
    )
    conv = str(
        corp.get("fiscal_year_convention")
        or (company_doc or {}).get("fiscal_year_convention")
        or "end"
    )
    return fye_code, weekday, conv


def classify_comparative_fact_period(
    fact: Dict[str, Any],
    *,
    statement_type: str,
    fye_code: str,
    weekday: Optional[Any] = None,
    fy_convention: str = "end",
) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """Classify a comparative fact into ``(target_form_type, period_kind, reporting_period)``.

    Returns ``None`` if the fact's period does not map cleanly to a standard
    annual, standalone quarterly, or YTD cash-flow comparative slot.
    """
    period_str = str(fact.get("period") or "")
    p_type = fact.get("period_type")
    start_dt = _parse_ymd(
        fact.get("start_date")
    ) or PeriodParser.extract_start_date_from_period_string(period_str)
    end_dt = _parse_ymd(
        fact.get("end_date")
    ) or PeriodParser.extract_end_date_from_period_string(period_str)
    if end_dt is None:
        return None
    end_str = end_dt.strftime("%Y-%m-%d")

    is_instant = p_type == "instant" or (start_dt is None and " to " not in period_str)
    fy = FiscalYearCalculator.determine_fiscal_year_from_date(
        end_dt, fye_code, weekday, fy_convention
    )
    if not fy:
        return None

    if is_instant:
        fye_dt = FiscalYearCalculator._fiscal_year_end_date(
            fy, fye_code, weekday, fy_convention
        )
        if fye_dt is not None and abs((end_dt - fye_dt).days) <= 12:
            return (
                "10-K",
                "annual",
                {"fiscal_year": fy, "period_date": end_str, "end_date": end_dt},
            )
        q = FiscalYearCalculator.determine_quarter_from_date(
            end_dt, fye_code, weekday, fy_convention
        )
        if q in (1, 2, 3):
            return (
                "10-Q",
                "quarterly",
                {
                    "fiscal_year": fy,
                    "quarter": q,
                    "period_date": end_str,
                    "end_date": end_dt,
                },
            )
        return None

    if start_dt is None:
        return None
    days = (end_dt - start_dt).days
    if 340 <= days <= 380:
        return (
            "10-K",
            "annual",
            {"fiscal_year": fy, "period_date": end_str, "end_date": end_dt},
        )
    if 75 <= days <= 116:
        q = FiscalYearCalculator.determine_quarter_from_date(
            end_dt, fye_code, weekday, fy_convention
        )
        if q in (1, 2, 3, 4):
            return (
                "10-Q",
                "quarterly",
                {
                    "fiscal_year": fy,
                    "quarter": q,
                    "period_date": end_str,
                    "end_date": end_dt,
                },
            )
        return None
    if statement_type == "cashflow":
        if 168 <= days <= 198:
            return (
                "10-Q",
                "ytd_6m",
                {
                    "fiscal_year": fy,
                    "quarter": 2,
                    "period_date": end_str,
                    "end_date": end_dt,
                },
            )
        if 258 <= days <= 290:
            return (
                "10-Q",
                "ytd_9m",
                {
                    "fiscal_year": fy,
                    "quarter": 3,
                    "period_date": end_str,
                    "end_date": end_dt,
                },
            )
    return None


def extract_comparative_period_slices(
    concrete_concepts: List[Dict[str, Any]],
    *,
    statement_type: str,
    form_type: str,
    primary_reporting_period: Optional[Dict[str, Any]],
    company_doc: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Group comparative main-line and dimensional facts into clean period slices."""
    if not concrete_concepts:
        return []

    fye_code, weekday, fy_conv = _resolve_fye_params(
        company_doc, primary_reporting_period, form_type
    )
    primary_fy = (primary_reporting_period or {}).get("fiscal_year")
    primary_q = (
        None
        if is_annual_form(form_type)
        else (primary_reporting_period or {}).get("quarter")
    )
    primary_end = _parse_ymd(
        (primary_reporting_period or {}).get("period_date")
        or (primary_reporting_period or {}).get("end_date")
    )

    slices: Dict[Tuple[str, int, Optional[int]], Dict[str, Any]] = {}
    seen_concepts_per_slice: Dict[Tuple[str, int, Optional[int]], set] = {}

    def _is_primary_slot(period_kind: str, rp: Dict[str, Any]) -> bool:
        fy = rp.get("fiscal_year")
        q = rp.get("quarter")
        if period_kind == "annual" and is_annual_form(form_type) and fy == primary_fy:
            return True
        if (
            period_kind == "quarterly"
            and not is_annual_form(form_type)
            and fy == primary_fy
            and q == primary_q
        ):
            return True
        if period_kind in ("ytd_6m", "ytd_9m") and fy == primary_fy and q == primary_q:
            return True
        # Never treat a future period after the primary period as a comparative prior period
        end_dt = rp.get("end_date")
        if (
            primary_end
            and isinstance(end_dt, datetime)
            and (end_dt - primary_end).days > 10
        ):
            return True
        return False

    def _ensure_slice(
        target_ft: str, p_kind: str, rp: Dict[str, Any]
    ) -> Dict[str, Any]:
        key = (p_kind, int(rp["fiscal_year"]), rp.get("quarter"))
        if key not in slices:
            slices[key] = {
                "target_form_type": target_ft,
                "period_kind": p_kind,
                "reporting_period": rp,
                "concepts": [],
                "dimensional_facts": [],
            }
            seen_concepts_per_slice[key] = set()
        return slices[key]

    for item in concrete_concepts:
        if item.get("abstract"):
            continue
        c_name = item.get("concept")
        if not c_name:
            continue
        is_calc = bool(item.get("calculated", False))

        for cf in item.get("comparative_facts") or []:
            if not isinstance(cf, dict) or cf.get("value") is None:
                continue
            classified = classify_comparative_fact_period(
                cf,
                statement_type=statement_type,
                fye_code=fye_code,
                weekday=weekday,
                fy_convention=fy_conv,
            )
            if not classified:
                continue
            target_ft, p_kind, rp = classified
            if _is_primary_slot(p_kind, rp):
                continue
            key = (p_kind, int(rp["fiscal_year"]), rp.get("quarter"))
            sl = _ensure_slice(target_ft, p_kind, rp)
            if c_name in seen_concepts_per_slice[key]:
                continue
            seen_concepts_per_slice[key].add(c_name)
            try:
                fval = float(cf["value"])
            except (TypeError, ValueError):
                continue
            sl["concepts"].append(
                {
                    "concept": c_name,
                    "label": cf.get("label") or item.get("label"),
                    "value": fval,
                    "period": cf.get("period") or rp["period_date"],
                    "fact_id": cf.get("fact_id"),
                    "context_id": cf.get("context_id"),
                    "source_concept": cf.get("concept") or c_name,
                    "decimals": cf.get("decimals")
                    if cf.get("decimals") is not None
                    else item.get("decimals"),
                    "unit": cf.get("unit") or item.get("unit"),
                    "period_type": cf.get("period_type"),
                    # the line's label says whether it is shown negated (D-170)
                    "preferred_label_role": cf.get("preferred_label_role")
                    or item.get("preferred_label_role"),
                    "calculated": is_calc,
                    "source": "comparative_xbrl",
                }
            )

        for cdf in item.get("comparative_dimensional_facts") or []:
            if not isinstance(cdf, dict) or cdf.get("value") is None:
                continue
            classified = classify_comparative_fact_period(
                cdf,
                statement_type=statement_type,
                fye_code=fye_code,
                weekday=weekday,
                fy_convention=fy_conv,
            )
            if not classified:
                continue
            target_ft, p_kind, rp = classified
            if _is_primary_slot(p_kind, rp):
                continue
            sl = _ensure_slice(target_ft, p_kind, rp)
            try:
                dval = float(cdf["value"])
            except (TypeError, ValueError):
                continue
            dim_copy = dict(cdf)
            dim_copy["value"] = dval
            dim_copy.setdefault("concept_name", c_name)
            sl["dimensional_facts"].append(
                {
                    "parent_concept": c_name,
                    "dimension_data": dim_copy,
                }
            )

    ordered = sorted(
        slices.values(),
        key=lambda s: (
            s["reporting_period"]["fiscal_year"],
            s["reporting_period"].get("quarter") or 0,
            s["period_kind"],
        ),
    )
    return ordered
