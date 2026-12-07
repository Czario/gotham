"""Parent-specific names for segmentation (dimensional grouping) headers.

Moved from ``application/filings/steps/hierarchy.py`` so the hierarchy step and
its tools no longer import each other (review F12, D-130). Pure: no I/O.
"""

from __future__ import annotations

import re
from typing import Optional


def build_parent_specific_segmentation_header(
    parent_concept: Optional[str],
    parent_label: Optional[str] = None,
    segment_type_or_header: Optional[str] = None,
) -> tuple[str, str]:
    """Build a parent-specific ``(custom_concept, human_label)`` for a segmentation header.

    Every parent line item (e.g. Revenue / Net Sales, Cost of Products Sold / Cost of Revenue,
    SG&A, R&D, Goodwill, Stock-based compensation) receives a distinct ``custom:`` concept name
    and a distinct human-readable label that starts with the parent's label so it is immediately
    clear in the UI which line item is being segmented.
    """
    p_local = str(parent_concept or "").split(":")[-1]
    p_low = p_local.lower()

    if any(k in p_low for k in ("revenue", "salesrevenue", "revenues")):
        p_prefix = "Revenue"
    elif any(
        k in p_low
        for k in (
            "costofgoodsandservicessold",
            "costofrevenue",
            "costofgoods",
            "costofsales",
        )
    ):
        p_prefix = "CostOfRevenue"
    elif "sellinggeneralandadministrative" in p_low:
        p_prefix = "SGA"
    elif "researchanddevelopment" in p_low:
        p_prefix = "RD"
    elif "operatingexpenses" in p_low:
        p_prefix = "OperatingExpenses"
    elif "operatingincomeloss" in p_low:
        p_prefix = "OperatingIncome"
    elif "sharebasedcompensation" in p_low:
        p_prefix = "ShareBasedCompensation"
    elif "incomelossfromequitymethodinvestments" in p_low or "equitymethod" in p_low:
        p_prefix = "EquityMethod"
    elif "noncontrollinginterest" in p_low:
        p_prefix = "NoncontrollingInterest"
    elif "depreciation" in p_low:
        p_prefix = "Depreciation"
    elif "goodwill" in p_low:
        p_prefix = "Goodwill"
    elif "intangible" in p_low:
        p_prefix = "IntangibleAssets"
    elif "propertyplantandequipment" in p_low:
        p_prefix = "PPE"
    elif "inventory" in p_low:
        p_prefix = "Inventory"
    elif "accountsreceivable" in p_low:
        p_prefix = "AccountsReceivable"
    elif "cashandcashequivalents" in p_low:
        p_prefix = "Cash"
    elif "debt" in p_low:
        p_prefix = "Debt"
    elif p_local:
        words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\W|$)|\d+", p_local)
        p_prefix = "".join(w.capitalize() for w in words[:3]) or "LineItem"
    else:
        p_prefix = "LineItem"

    raw_seg = str(segment_type_or_header or "").split(":")[-1].strip()
    seg_low = raw_seg.lower()
    if any(k in seg_low for k in ("prod", "serv")):
        seg_tag = "ProductSegmentation"
        seg_lbl = "Product Segmentation"
    elif any(k in seg_low for k in ("geo", "country", "region")):
        seg_tag = "GeographicSegmentation"
        seg_lbl = "Geographic Segmentation"
    elif "awardtype" in seg_low or "award_type" in seg_low:
        seg_tag = "AwardTypeSegmentation"
        seg_lbl = "Award Type Segmentation"
    elif "incomestatementlocation" in seg_low:
        seg_tag = "IncomeStatementLocationSegmentation"
        seg_lbl = "Income Statement Location Segmentation"
    elif "investment" in seg_low or "cash_securities" in seg_low:
        seg_tag = "InvestmentSegmentation"
        seg_lbl = "Investment Segmentation"
    elif "fair_value" in seg_low or "fairvalue" in seg_low:
        seg_tag = "FairValueSegmentation"
        seg_lbl = "Fair Value Segmentation"
    elif "derivative" in seg_low:
        seg_tag = "DerivativeSegmentation"
        seg_lbl = "Derivative Segmentation"
    elif "relatedparty" in seg_low or "related_party" in seg_low:
        seg_tag = "RelatedPartySegmentation"
        seg_lbl = "Related Party Segmentation"
    elif any(k in seg_low for k in ("seg", "bus", "oper", "consolidat")):
        seg_tag = "SegmentSegmentation"
        seg_lbl = "Segment Segmentation"
    elif raw_seg:
        words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\W|$)|\d+", raw_seg)
        filtered = [
            w
            for w in words
            if w.lower() not in ("custom", "segmentation", "segments", "breakdown")
        ]
        if filtered:
            seg_tag = "".join(w.capitalize() for w in filtered) + "Segmentation"
            seg_lbl = " ".join(w.capitalize() for w in filtered) + " Segmentation"
        else:
            seg_tag = "SegmentSegmentation"
            seg_lbl = "Segment Segmentation"
    else:
        seg_tag = "SegmentSegmentation"
        seg_lbl = "Segment Segmentation"

    if seg_tag.lower().startswith(p_prefix.lower()):
        custom_concept = f"custom:{seg_tag}"
    else:
        custom_concept = f"custom:{p_prefix}{seg_tag}"

    clean_parent_lbl = (parent_label or "").strip().rstrip(":")
    if not clean_parent_lbl:
        clean_parent_lbl = re.sub(
            r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", p_prefix
        ).strip()

    if clean_parent_lbl.lower() in seg_lbl.lower():
        human_label = seg_lbl
    else:
        human_label = f"{clean_parent_lbl} {seg_lbl}"

    return custom_concept, human_label
