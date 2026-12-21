"""Tools for the unified hierarchy agent.

The tools are read/propose-only and never write MongoDB. ``lint_hierarchy``
is advisory; the agent chooses whether to act on it. For an approved concept
alias, ``decide_mapping`` enforces the newest-observed-period rule for choosing
the surviving tag.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Optional

from pydantic import Field

from gotham.harness.tools.schema import JsonArray, JsonObject, loads_if_str, tool
from gotham.domain.concepts.segmentation import (
    build_parent_specific_segmentation_header,
)
from gotham.domain.concepts.canonical import are_distinct_net_income
from gotham.domain.concepts.dimension_axes import same_member
from gotham.domain.periods.fiscal import is_annual_form
from gotham.application.sec_sources import sec_sources

_EMPTY_JSON_ARRAY: Any = Field(default_factory=list)


def _concept_tokens(concept: Optional[str], label: Optional[str] = None) -> set[str]:
    """Tokenize a concept name (and optional label) for heuristic similarity."""
    text = f"{concept or ''} {label or ''}"
    words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\W|$)|\d+", text)
    stopwords = {
        "us",
        "gaap",
        "custom",
        "and",
        "or",
        "of",
        "in",
        "the",
        "for",
        "with",
        "member",
        "axis",
        "line",
        "items",
    }
    return {w.lower() for w in words if len(w) > 2 and w.lower() not in stopwords}


def fmt_row(row: dict) -> str:
    flags = []
    if row.get("abstract"):
        flags.append("abstract")
    if row.get("hide") or str(row.get("path") or "") == "555":
        flags.append("supplementary/555")
    if row.get("dimension_concept"):
        flags.append("dim")
    if row.get("parent_concept"):
        flags.append(f"parent={row['parent_concept']}")
    if row.get("sec_parent_concept") and row.get("sec_parent_concept") != row.get(
        "parent_concept"
    ):
        flags.append(f"sec_parent={row['sec_parent_concept']}")
    if row.get("calc_parent_concept") and row.get("calc_parent_concept") != row.get(
        "parent_concept"
    ):
        flags.append(f"calc_parent={row['calc_parent_concept']}")
    if row.get("parent_header"):
        flags.append(f"parent_header={row['parent_header']}")
    if row.get("segment_type"):
        flags.append(f"segment={row['segment_type']}")
    if row.get("latest_period"):
        flags.append(f"latest_period={row['latest_period']}")
    flag = f"  [{','.join(flags)}]" if flags else ""
    return (
        f"{str(row.get('path') or '-'):<14} {str(row.get('order_key') or '-'):<4} "
        f"{row.get('concept', '?')}"
        + (f" ({row.get('label')})" if row.get("label") else "")
        + flag
    )


# Alias with underscore for backwards compatibility
_fmt_row = fmt_row

_INCOME_ROOT_LOCALS = {
    "Revenues",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "RevenuesNetOfInterestExpense",
    "InterestAndNoninterestRevenue",
    "CostOfGoodsAndServicesSold",
    "CostOfRevenue",
    "CostOfGoodsSold",
    "GrossProfit",
    "OperatingExpenses",
    "CostsAndExpenses",
    "NoninterestExpense",
    "OperatingIncomeLoss",
    "NonoperatingIncomeExpense",
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic",
    "IncomeLossFromContinuingOperations",
    "IncomeTaxExpenseBenefit",
    "NetIncomeLoss",
    "ProfitLoss",
    "NetIncomeLossAvailableToCommonStockholdersBasic",
    "ComprehensiveIncomeNetOfTax",
    "EarningsPerShareBasic",
    "EarningsPerShareDiluted",
    "WeightedAverageNumberOfSharesOutstandingBasic",
    "WeightedAverageNumberOfDilutedSharesOutstanding",
}

_OPEX_CHILD_LOCALS = {
    "ResearchAndDevelopmentExpense",
    "ResearchAndDevelopmentExpenseSoftwareExcludingAcquiredInProcessCost",
    "SellingGeneralAndAdministrativeExpense",
    "SellingAndMarketingExpense",
    "SellingExpense",
    "MarketingExpense",
    "GeneralAndAdministrativeExpense",
    "RestructuringCharges",
    "RestructuringSettlementAndImpairmentProvisions",
}

_NONOP_CHILD_LOCALS = {
    "InterestIncomeExpenseNet",
    "InterestIncomeExpenseNonoperatingNet",
    "InterestExpense",
    "InterestExpenseNonoperating",
    "InvestmentIncomeInterest",
    "InterestIncomeOperating",
    "OtherNonoperatingIncomeExpense",
}


def build_unified_hierarchy_tools(
    stored_rows: list[dict],
    filing_rows: list[dict],
    proposal: dict,
    *,
    statement_type: str = "",
    form_type: str = "",
    company_cik: str = "",
    stored_paths: dict | None = None,
    occupied_paths: set | None = None,
    identity_paths: dict | None = None,
    identity_order_keys: dict | None = None,
    materialize: Any = None,
    sec_presentation: dict | None = None,
    no_new_concept: bool = False,
    verifier_llm: Any = None,
) -> list[Any]:
    """Build the hierarchy agent's clean action toolset and pre-computed context.

    ``proposal`` is populated with ``_context_dump`` and ``_sec_pres_dump`` so
    the agent receives all context upfront in ``task`` without burning LLM turns
    on redundant read tools. ``propose_hierarchy`` / ``move_row`` / ``remove_row``
    materialize and structurally lint inline.
    """
    stored_names = {r.get("concept") for r in stored_rows if r.get("concept")}
    filing_names = {r.get("concept") for r in filing_rows if r.get("concept")}
    stored_period_by_concept = {
        str(r.get("concept")): r.get("_latest_period_rank")
        for r in stored_rows
        if r.get("concept")
    }
    filing_period_by_concept = {
        str(r.get("concept")): r.get("_latest_period_rank")
        for r in filing_rows
        if r.get("concept")
    }
    stored_figures_by_concept: dict[str, dict[str, float]] = {
        str(r.get("concept")): dict(r.get("_figures") or {})
        for r in stored_rows
        if r.get("concept") and r.get("_figures")
    }
    filing_figures_by_concept: dict[str, dict[str, float]] = {}
    all_filing_periods: set[str] = set()
    for r in filing_rows:
        c_name = r.get("concept")
        if not c_name:
            continue
        figs: dict[str, float] = {}
        if isinstance(r.get("_figures"), dict):
            for pk, pv in r["_figures"].items():
                if isinstance(pv, (int, float)) and not isinstance(pv, bool):
                    figs[str(pk)] = float(pv)
        lp = r.get("latest_period")
        val = r.get("value")
        if lp and isinstance(val, (int, float)) and not isinstance(val, bool):
            figs.setdefault(str(lp), float(val))
        if figs:
            filing_figures_by_concept[str(c_name)] = figs
            all_filing_periods.update(figs.keys())
    known_names = stored_names | filing_names

    cadence = "Annual (10-K/20-F)" if is_annual_form(form_type) else "Quarterly (10-Q)"
    scope_banner = (
        f"[{company_cik or '?'} | {statement_type.upper() or 'STATEMENT'} | {cadence}]"
    )

    def _format_filing_hierarchy() -> str:
        main = [r for r in filing_rows if not r.get("dimension_concept")]
        dims = [r for r in filing_rows if r.get("dimension_concept")]
        main_lbl_by_c = {
            str(r.get("concept") or ""): str(r.get("label") or "") for r in main
        }

        def fmt_dim(d: dict) -> str:
            base = fmt_row(d)
            pc = str(d.get("parent_concept") or "")
            seg = d.get("segment_type")
            if pc:
                sug_c, sug_lbl = build_parent_specific_segmentation_header(
                    pc, main_lbl_by_c.get(pc), seg
                )
                return f"{base}  [suggested parent_header={sug_c!r} label={sug_lbl!r}]"
            return base

        out = (
            f"FILING LINE ITEMS {scope_banner} ({len(main)}):\n"
            + "\n".join(fmt_row(r) for r in main)
            + f"\n\nFILING DIMENSIONAL MEMBERS ({len(dims)}):\n"
            + "\n".join(fmt_dim(r) for r in dims)
        )
        return out

    def _format_sec_presentation_tree() -> str:
        if not sec_presentation:
            return ""
        sec_str = sec_sources().format_sec_presentation_tree(
            sec_presentation, statement_type
        )
        return "" if sec_str.startswith("No raw SEC") else sec_str

    def _format_hierarchy_diff() -> str:
        if not stored_rows:
            return f"NO STORED HIERARCHY for {scope_banner} (this is a fresh seed). All filing concepts are new. Build the whole tree from query_filing_hierarchy()."

        stored_main_map = {
            r.get("concept"): r
            for r in stored_rows
            if not r.get("dimension_concept") and r.get("concept") and r.get("path")
        }
        stored_dims_map = {
            (r.get("parent_concept") or r.get("parent"), r.get("concept")): r
            for r in stored_rows
            if r.get("dimension_concept") and r.get("concept") and r.get("path")
        }
        stored_headers = [
            r for r in stored_rows if str(r.get("concept", "")).startswith("custom:")
        ]

        stored_main_sorted = sorted(
            (
                r
                for r in stored_rows
                if not r.get("dimension_concept") and r.get("concept")
            ),
            key=lambda r: (str(r.get("path") or ""), str(r.get("order_key") or "")),
        )
        stored_dims_sorted = sorted(
            (r for r in stored_rows if r.get("dimension_concept") and r.get("concept")),
            key=lambda r: (
                str(r.get("parent_concept") or ""),
                str(r.get("order_key") or ""),
            ),
        )

        filing_main = [
            r
            for r in filing_rows
            if not r.get("dimension_concept") and r.get("concept")
        ]
        filing_dims = [
            r for r in filing_rows if r.get("dimension_concept") and r.get("concept")
        ]

        matched_main = [r for r in filing_main if r["concept"] in stored_main_map]
        matched_dims = [
            r
            for r in filing_dims
            if (r.get("parent_concept") or r.get("parent"), r["concept"])
            in stored_dims_map
        ]
        new_main = [r for r in filing_main if r["concept"] not in stored_main_map]
        new_dims = [
            r
            for r in filing_dims
            if (r.get("parent_concept") or r.get("parent"), r["concept"])
            not in stored_dims_map
        ]

        all_filing_concepts = {
            r.get("concept") for r in filing_rows if r.get("concept")
        }
        stored_absent = [
            r for r in stored_rows if r.get("concept") not in all_filing_concepts
        ]

        lines = [
            f"=== HIERARCHY DELTA {scope_banner} ===",
            "NOTE: The existing stored hierarchy is authoritative except for an approved alias promotion to a strictly newer incoming period.",
            "DO NOT redefine stored concepts! Propose ONLY decisions for NEW concepts below; decide_mapping enforces the period-based surviving tag.",
            f"SUMMARY: {len(matched_main) + len(matched_dims)} matched, {len(new_main)} new line item(s), {len(new_dims)} new dim member(s), {len(stored_absent)} stored absent.\n",
        ]

        if new_main or new_dims:
            lines.append("=" * 60)
            lines.append(
                f"NEW INCOMING CONCEPTS ({len(new_main) + len(new_dims)}) — REQUIRE DECISION (merge or insert):"
            )
            lines.append("Rules for incremental adjustment:")
            lines.append(
                "  1. If alias/rename: decide_mapping({'concept': '...', 'same_as': '...'}); the newer observed period determines which tag survives."
            )
            lines.append(
                "  2. If new line item: propose_hierarchy(rows_json=[...]) passing ONLY the new concept(s)"
            )
            lines.append(
                "     Specify 'parent' and 'position' among siblings. Stored rows are kept automatically."
            )
            lines.append(
                "  3. If new dim member: propose_hierarchy(dims_json=[...]) passing ONLY the new member(s)"
            )
            lines.append("-" * 60)

            for r in new_main:
                c = str(r.get("concept", ""))
                lbl = r.get("label") or ""
                p = r.get("parent_concept") or r.get("parent")

                # Heuristic / semantic candidate finding for AI decide_mapping
                c_tokens = _concept_tokens(c, lbl)
                candidate_matches = []
                for sr in stored_rows:
                    if sr.get("dimension_concept"):
                        continue
                    sr_concept = str(sr.get("concept", ""))
                    sr_label = sr.get("label") or ""
                    from gotham.domain.concepts.line_match import (
                        are_incompatible_concepts,
                        figures_contradict,
                    )

                    if are_incompatible_concepts(c, sr_concept, lbl, sr_label):
                        continue
                    if figures_contradict(
                        filing_figures_by_concept.get(c, {}),
                        stored_figures_by_concept.get(sr_concept, {}),
                        all_filing_periods,
                    ):
                        continue
                    sr_tokens = _concept_tokens(sr_concept, sr_label)
                    overlap = c_tokens & sr_tokens
                    exact_label_match = bool(
                        lbl
                        and sr_label
                        and lbl.strip().lower() == sr_label.strip().lower()
                    )
                    is_absent = sr in stored_absent

                    score = len(overlap)
                    if exact_label_match:
                        score += 5
                    if is_absent:
                        score += 2

                    if score >= 2 or exact_label_match or (overlap and is_absent):
                        reasons = []
                        if exact_label_match:
                            reasons.append("exact label match")
                        if overlap:
                            reasons.append(f"shared keywords: {list(overlap)[:3]}")
                        if is_absent:
                            reasons.append(
                                "previously reported but absent in this filing"
                            )
                        reason_desc = f" ({', '.join(reasons)})" if reasons else ""
                        candidate_matches.append((score, f"{sr_concept}{reason_desc}"))
                candidate_matches.sort(key=lambda x: x[0], reverse=True)
                top_cands = [item[1] for item in candidate_matches[:3]]
                cand_str = (
                    f" | Potentially related stored rows (default: keep separate unless strictly identical): {top_cands}"
                    if top_cands
                    else ""
                )
                incoming_period = (
                    f"; incoming latest_period={r.get('latest_period') or 'unknown'}"
                )

                parent_info = ""
                siblings_info = []
                if p:
                    stored_p = stored_main_map.get(p)
                    if stored_p:
                        parent_info = f"Stored Parent: {p} (Label: '{stored_p.get('label')}', Path: {stored_p.get('path')})"
                        siblings = [
                            s
                            for s in stored_main_sorted
                            if s.get("parent_concept") == p or s.get("parent") == p
                        ]
                        if siblings:
                            siblings_desc = [
                                f"{s.get('concept')} (Order key: {s.get('order_key') or '-'})"
                                for s in siblings[:5]
                            ]
                            siblings_info.append(
                                f"Existing siblings under parent ({len(siblings)}): {', '.join(siblings_desc)}"
                            )
                            siblings_info.append(
                                f"Suggested position to append after siblings: position={len(siblings) + 1}"
                            )
                    else:
                        parent_info = f"Filing Parent: {p} (NOTE: this parent is not in stored DB — choose stored parent from universal blueprint)"
                else:
                    parent_info = (
                        "Filing Parent: None (reported as root in filing linkbase)"
                    )

                val_str = (
                    f" | value={r.get('value')}" if r.get("value") is not None else ""
                )
                lines.append(
                    f'  * [NEW LINE ITEM] {c} ("{lbl}"){val_str}{incoming_period}'
                )
                lines.append(f"      {parent_info}{cand_str}")
                for s_line in siblings_info:
                    lines.append(f"      {s_line}")
                lines.append("")

            for r in new_dims:
                c = str(r.get("concept", ""))
                lbl = r.get("label") or ""
                parent_c = r.get("parent_concept") or r.get("parent")
                d_tokens = _concept_tokens(c, lbl)
                dim_cands = []
                for sd in stored_dims_sorted:
                    if (sd.get("parent_concept") or sd.get("parent")) != parent_c:
                        continue
                    sd_c = str(sd.get("concept", ""))
                    sd_lbl = sd.get("label") or ""
                    sd_tokens = _concept_tokens(sd_c, sd_lbl)
                    overlap = d_tokens & sd_tokens
                    exact_lbl = bool(
                        lbl and sd_lbl and lbl.strip().lower() == sd_lbl.strip().lower()
                    )
                    is_absent = sd in stored_absent
                    score = (
                        len(overlap) + (5 if exact_lbl else 0) + (2 if is_absent else 0)
                    )
                    if score >= 1 and (overlap or exact_lbl):
                        reasons = []
                        if exact_lbl:
                            reasons.append("exact label match")
                        if overlap:
                            reasons.append(f"shared keywords: {list(overlap)[:3]}")
                        if is_absent:
                            reasons.append("absent in this filing")
                        dim_cands.append((score, f"{sd_c} ({', '.join(reasons)})"))
                dim_cands.sort(key=lambda x: x[0], reverse=True)
                extra = []
                if parent_c:
                    stored_p = stored_main_map.get(parent_c)
                    parent_desc = f"parent line: {parent_c}" + (
                        f" (Path: {stored_p.get('path')})" if stored_p else ""
                    )
                    extra.append(parent_desc)
                    matching_headers = [
                        sh.get("concept")
                        for sh in stored_headers
                        if (
                            sh.get("parent_concept") == parent_c
                            or sh.get("parent") == parent_c
                        )
                    ]
                    if matching_headers:
                        extra.append(
                            f"existing headers under parent: {matching_headers}"
                        )
                    dim_siblings = [
                        sd
                        for sd in stored_dims_sorted
                        if (
                            sd.get("parent_concept") == parent_c
                            or sd.get("parent") == parent_c
                        )
                    ]
                    if dim_siblings:
                        extra.append(
                            f"existing member siblings ({len(dim_siblings)}): {[ds.get('concept') for ds in dim_siblings[:4]]}"
                        )
                if dim_cands:
                    extra.append(
                        f"High-Probability Alias Candidates to merge via decide_mapping: {[dc[1] for dc in dim_cands[:3]]}"
                    )
                extra_str = f"\n      ({'; '.join(extra)})" if extra else ""
                val_str = (
                    f" | value={r.get('value')}" if r.get("value") is not None else ""
                )
                lines.append(f'  * [NEW DIM MEMBER] {c} ("{lbl}"){val_str}{extra_str}')
                lines.append("")
            lines.append("=" * 60)
            lines.append("")

        if stored_headers:
            lines.append("EXISTING STORED GROUPING HEADERS (reuse these exact names):")
            for h in stored_headers:
                lines.append(f"  {fmt_row(h)}")
            lines.append("")

        lines.append(
            f"MATCHED CONCEPTS ({len(matched_main) + len(matched_dims)}) — ALREADY IN STORED HIERARCHY:"
        )
        filing_main_names = {r["concept"] for r in filing_main}
        filing_dims_names = {r["concept"] for r in filing_dims}
        for stored_r in stored_main_sorted:
            if stored_r["concept"] in filing_main_names:
                lines.append(f"  {fmt_row(stored_r)}")
        for stored_d in stored_dims_sorted:
            if stored_d["concept"] in filing_dims_names:
                lines.append(f"  {fmt_row(stored_d)} [dim]")

        if stored_absent:
            lines.append("")
            lines.append(
                f"STORED CONCEPTS ABSENT FROM THIS FILING ({len(stored_absent)}):"
            )
            for r in stored_absent:
                lines.append(f"  {fmt_row(r)}")

        return "\n".join(lines)

    @tool
    def decide_mapping(concept_json: JsonObject) -> str:
        """Record an equivalence decision; choose the winner by latest period."""
        # validated by the tool schema (HAR-15b): already a list/dict
        parsed = loads_if_str(concept_json)
        concept = parsed.get("concept")
        same_as = parsed.get("same_as")
        keep_tag = parsed.get("keep_tag", "stored")
        if not isinstance(concept, str) or not concept:
            return "Error: 'concept' must be a non-empty string."
        if same_as is not None:
            if not isinstance(same_as, str):
                return "Error: 'same_as' must be null or a string."
            if same_as not in stored_names:
                return (
                    f"Error: '{same_as}' is not a stored concept. Choose null or one "
                    f"of the stored names (query_stored_hierarchy / query_hierarchy_diff)."
                )
            c_loc = concept.split(":")[-1]
            s_loc = same_as.split(":")[-1]
            if (
                c_loc in ("CostsAndExpenses", "TotalCostsAndExpenses")
                and s_loc in ("OperatingExpenses", "TotalOperatingExpenses")
            ) or (
                s_loc in ("CostsAndExpenses", "TotalCostsAndExpenses")
                and c_loc in ("OperatingExpenses", "TotalOperatingExpenses")
            ):
                return (
                    f"Error: '{concept}' (total costs + operating expenses) is NOT equivalent to "
                    f"'{same_as}' (operating expenses only). Keep them separate or pass same_as=null."
                )
            member_names = {
                r.get("concept")
                for r in (*stored_rows, *filing_rows)
                if r.get("dimension_concept")
            }
            if (
                concept in member_names
                and same_as in member_names
                and not same_member(concept, same_as)
            ):
                return (
                    f"Error: '{concept}' and '{same_as}' are different breakdown members "
                    f"(different names), so their values must not be mixed in one row. "
                    f"Keep them separate or pass same_as=null."
                )
            if are_distinct_net_income(concept, same_as):
                return (
                    f"Error: '{concept}' and '{same_as}' are different measures "
                    f"(consolidated vs attributable to the company or to minority "
                    f"holders). Keep them separate or pass same_as=null."
                )
            from gotham.domain.concepts.line_match import (
                are_incompatible_concepts,
                compare_figures,
                figures_contradict,
                is_distinct_official_tags,
            )

            inc_lbl = next(
                (r.get("label") for r in filing_rows if r.get("concept") == concept),
                None,
            )
            sto_lbl = next(
                (r.get("label") for r in stored_rows if r.get("concept") == same_as),
                None,
            )
            conflict = are_incompatible_concepts(concept, same_as, inc_lbl, sto_lbl)
            if conflict:
                return (
                    f"Error: '{concept}' and '{same_as}' are incompatible financial "
                    f"concepts ({conflict}) and must NOT be merged. Keep them separate "
                    f"or pass same_as=null."
                )
            inc_figs = filing_figures_by_concept.get(concept, {})
            sto_figs = stored_figures_by_concept.get(same_as, {})
            contradiction = figures_contradict(inc_figs, sto_figs, all_filing_periods)
            if contradiction:
                return (
                    f"Error: comparative figures contradict merging '{concept}' into "
                    f"'{same_as}' ({contradiction}). Keep them separate or pass same_as=null."
                )
            if (
                is_distinct_official_tags(concept, same_as)
                and compare_figures(inc_figs, sto_figs) is not True
                and verifier_llm is not None
            ):
                from gotham.application.normalization.concept_equivalence import (
                    verify_concept_equivalence,
                )

                approved, verdict = verify_concept_equivalence(
                    verifier_llm,
                    statement_type=statement_type,
                    incoming_concept=concept,
                    incoming_label=inc_lbl,
                    stored_concept=same_as,
                    stored_label=sto_lbl,
                    incoming_figures=inc_figs,
                    stored_figures=sto_figs,
                )
                if not approved:
                    return (
                        f"Error: '{concept}' and '{same_as}' are distinct official "
                        f"taxonomy concepts without matching comparative figures and "
                        f"were rejected by the equivalence verifier ({verdict}). "
                        f"Keep them separate or pass same_as=null."
                    )
        if keep_tag not in ("stored", "incoming"):
            return "Error: keep_tag must be 'stored' or 'incoming'."
        if same_as is None:
            proposal.setdefault("merges", {})[concept] = {
                "same_as": None,
                "keep_tag": "stored",
                "reason": parsed.get("reason") or "",
            }
            if no_new_concept:
                return f"OK — '{concept}' left unmapped (will be skipped under --no-new-concept)."
            return f"OK — '{concept}' will be created as its own row."

        incoming_period = filing_period_by_concept.get(concept)
        stored_period = stored_period_by_concept.get(same_as)
        # In --no-new-concept mode the stored hierarchy is strictly locked: never
        # rename/promote stored concept tags, always keep the stored tag and path.
        if no_new_concept:
            keep_tag = "stored"
            period_decision = (
                "Stored concept locked (--no-new-concept); attaching values only."
            )
        elif (
            incoming_period is not None
            and stored_period is not None
            and incoming_period > stored_period
        ):
            keep_tag = "incoming"
            period_decision = (
                f"Incoming latest period {next((r.get('latest_period') for r in filing_rows if r.get('concept') == concept), 'unknown')} "
                f"is newer than stored latest period {next((r.get('latest_period') for r in stored_rows if r.get('concept') == same_as), 'none')}."
            )
        else:
            keep_tag = "stored"
            period_decision = (
                f"Stored latest period {next((r.get('latest_period') for r in stored_rows if r.get('concept') == same_as), 'unknown')} "
                f"is as recent as or newer than incoming latest period {next((r.get('latest_period') for r in filing_rows if r.get('concept') == concept), 'unknown')}, "
                "or a period could not be compared."
            )

        proposal.setdefault("merges", {})[concept] = {
            "same_as": same_as,
            "keep_tag": keep_tag,
            "reason": parsed.get("reason") or "",
        }
        _build_preview()
        if keep_tag == "incoming":
            # The loser's dimensional children must follow the surviving row.
            # Surface them so the AGENT places them (move_row) — persist never
            # computes their paths.
            children = [
                {
                    "concept": s.get("concept"),
                    "path": s.get("path"),
                    "order_key": s.get("order_key"),
                    "segment_type": s.get("segment_type"),
                    "parent_header": s.get("parent_header"),
                }
                for s in stored_rows
                if s.get("dimension_concept")
                and (s.get("parent_concept") or s.get("parent")) == same_as
            ]
            proposal["merges"][concept]["children"] = children
            return (
                f"OK — '{same_as}' merges into '{concept}'. {period_decision} "
                f"Concept tag and label updated in-place; stored path, order key, and any dimensional children are preserved as is."
            )
        return f"OK — '{concept}' merges into existing '{same_as}'. {period_decision}"

    def _merge_proposal_with_stored(
        parsed_rows: list[dict], parsed_dims: list[dict]
    ) -> tuple[list[dict], list[dict]]:
        if not stored_rows:
            return parsed_rows, parsed_dims

        # 1. Base main rows from stored
        merged_away = set()
        incoming_aliases: dict[str, str] = {}
        merge_renames: dict[str, tuple[str, Optional[str]]] = {}
        for c, m in (proposal.get("merges") or {}).items():
            if isinstance(m, dict):
                same_as = m.get("same_as")
                if same_as:
                    incoming_label = next(
                        (r.get("label") for r in filing_rows if r.get("concept") == c),
                        None,
                    )
                    if m.get("keep_tag") == "incoming":
                        # Stored concept same_as updates its concept to c and label to incoming_label.
                        # Stored placement (path, order_key, level, children) is kept as is!
                        merge_renames[str(same_as)] = (str(c), incoming_label)
                        incoming_aliases[str(c)] = str(same_as)
                    else:
                        merged_away.add(c)
                        incoming_aliases[str(c)] = str(same_as)

        # A stored-wins alias is not a second hierarchy row. Remove the incoming
        # alias from the proposal and route any proposed descendants to the
        # surviving stored parent.
        effective_rows = []
        for raw in parsed_rows:
            if not isinstance(raw, dict) or raw.get("concept") in incoming_aliases:
                continue
            row = dict(raw)
            if row.get("parent") in incoming_aliases:
                row["parent"] = incoming_aliases[row["parent"]]
            if row.get("parent_concept") in incoming_aliases:
                row["parent_concept"] = incoming_aliases[row["parent_concept"]]
            effective_rows.append(row)
        effective_dims = []
        for raw in parsed_dims:
            if not isinstance(raw, dict):
                continue
            raw_c = raw.get("concept") or raw.get("member")
            if raw_c in incoming_aliases:
                continue
            dim = dict(raw)
            for key in ("parent", "parent_concept"):
                if dim.get(key) in incoming_aliases:
                    dim[key] = incoming_aliases[dim[key]]
            effective_dims.append(dim)

        # Rows the agent explicitly REMOVED (remove_row) must not be merged back
        # from stored.  A spec with only a concept removes every parent; a spec
        # with both concept and parent removes just that one.
        removed = [s for s in (proposal.get("removed") or []) if isinstance(s, dict)]

        def _is_removed(concept: Any, parent: Any) -> bool:
            for spec in removed:
                if spec.get("concept") != concept:
                    continue
                if "parent" not in spec or spec.get("parent") == parent:
                    return True
            return False

        stored_main = []
        for s in stored_rows:
            if s.get("dimension_concept") or not s.get("concept"):
                continue
            orig_concept = s["concept"]
            if orig_concept in merge_renames:
                new_c, new_lbl = merge_renames[orig_concept]
                item = {
                    "concept": new_c,
                    "parent": s.get("parent_concept") or s.get("parent"),
                    "label": new_lbl or s.get("label"),
                    "order": s.get("order"),
                    "order_key": s.get("order_key"),
                    "level": s.get("level", 0),
                    "abstract": s.get("abstract", False),
                    "_is_stored": True,
                }
            else:
                if orig_concept in merged_away:
                    continue
                item = {
                    "concept": orig_concept,
                    "parent": s.get("parent_concept") or s.get("parent"),
                    "label": s.get("label"),
                    "order": s.get("order"),
                    "order_key": s.get("order_key"),
                    "level": s.get("level", 0),
                    "abstract": s.get("abstract", False),
                    "_is_stored": True,
                }
            # Remap parent if parent was renamed in merge
            p = item.get("parent")
            if p and str(p) in merge_renames:
                item["parent"] = merge_renames[str(p)][0]

            if not _is_removed(item["concept"], item.get("parent")):
                stored_main.append(item)
        stored_main_concepts = {s["concept"] for s in stored_main}
        parsed_row_concepts = {
            r.get("concept") for r in effective_rows if r.get("concept")
        }

        # If agent supplied all active stored concepts, treat as full replacement tree
        if stored_main_concepts and stored_main_concepts.issubset(parsed_row_concepts):
            final_rows = effective_rows
        else:
            # Incremental: retain stored, apply overrides, append new concepts
            overrides = {
                r.get("concept"): r for r in effective_rows if r.get("concept")
            }
            merged = []
            for s in stored_main:
                c = s["concept"]
                if c in overrides:
                    merged_row = dict(s)
                    merged_row.update(overrides[c])
                    merged_row["_is_stored"] = False
                    merged.append(merged_row)
                else:
                    merged.append(s)
            for r in effective_rows:
                if r.get("concept") and r["concept"] not in stored_main_concepts:
                    item = dict(r)
                    item["_is_stored"] = False
                    merged.append(item)
            final_rows = merged

        # 2. Base dimensional members from stored
        stored_dims = []
        for s in stored_rows:
            if not s.get("dimension_concept") or not (
                s.get("concept") or s.get("member")
            ):
                continue
            orig_concept = s.get("concept") or s.get("member")
            orig_parent = s.get("parent_concept") or s.get("parent")
            new_concept = orig_concept
            new_label = s.get("label")
            new_parent = orig_parent

            if orig_concept in merge_renames:
                new_concept, new_label = merge_renames[orig_concept]
                new_label = new_label or s.get("label")
            elif orig_concept in merged_away:
                continue
            if orig_parent and str(orig_parent) in merge_renames:
                new_parent = merge_renames[str(orig_parent)][0]

            item = {
                "concept": new_concept,
                "parent_concept": new_parent,
                "label": new_label,
                "segment_type": s.get("segment_type"),
                "parent_header": s.get("parent_header"),
                "order": s.get("order"),
                "order_key": s.get("order_key"),
                "_is_stored": True,
            }
            if not _is_removed(item["concept"], item.get("parent_concept")):
                stored_dims.append(item)
        stored_dim_concepts = {d["concept"] for d in stored_dims}
        parsed_dim_concepts = {
            d.get("concept") or d.get("member")
            for d in effective_dims
            if d.get("concept") or d.get("member")
        }

        if stored_dim_concepts and stored_dim_concepts.issubset(parsed_dim_concepts):
            final_dims = effective_dims
        else:
            dim_overrides = {
                (
                    d.get("parent_concept") or d.get("parent"),
                    d.get("concept") or d.get("member"),
                ): d
                for d in effective_dims
            }
            merged_dims = []
            for sd in stored_dims:
                key = (sd.get("parent_concept"), sd["concept"])
                if key in dim_overrides:
                    merged_dim = dict(sd)
                    merged_dim.update(dim_overrides[key])
                    merged_dim["_is_stored"] = False
                    merged_dims.append(merged_dim)
                else:
                    merged_dims.append(sd)
            for pd in effective_dims:
                c = pd.get("concept") or pd.get("member")
                parent_c = pd.get("parent_concept") or pd.get("parent")
                key = (parent_c, c)
                if key not in {
                    (d.get("parent_concept"), d.get("concept")) for d in merged_dims
                }:
                    norm_dim = dict(pd)
                    if "member" in norm_dim and "concept" not in norm_dim:
                        norm_dim["concept"] = norm_dim.pop("member")
                    if "parent" in norm_dim and "parent_concept" not in norm_dim:
                        norm_dim["parent_concept"] = norm_dim.pop("parent")
                    norm_dim["_is_stored"] = False
                    merged_dims.append(norm_dim)
            final_dims = merged_dims

        return final_rows, final_dims

    @tool
    def propose_hierarchy(
        rows_json: JsonArray = _EMPTY_JSON_ARRAY,
        dims_json: JsonArray = _EMPTY_JSON_ARRAY,
    ) -> str:
        """Submit (or revise) the tree proposal.
        - Either argument may be left out (e.g. only new dims): a call with one
          used to fail schema validation and cost the agent a turn.
        - Each call ACCUMULATES: rows are keyed by (parent, concept) and dims by
          (parent_concept, concept).
        - FRESH SEED: pass the complete tree per universal blueprint.
        - INCREMENTAL UPDATE: pass ONLY the new or modified concepts (with their
          'parent' and sibling 'position'). Stored rows are kept automatically!"""
        # validated by the tool schema (HAR-15b): already a list/dict
        parsed_rows = loads_if_str(rows_json or [])

        # validated by the tool schema (HAR-15b): already a list/dict
        parsed_dims = loads_if_str(dims_json or [])

        # Enforce parent-specific segmentation header concept names and labels when
        # running on SEC filings (or when generic 'custom:SegmentSegmentation' is proposed)
        filing_main_lbl = {
            str(fr.get("concept") or ""): str(fr.get("label") or "")
            for fr in filing_rows
            if isinstance(fr, dict)
            and fr.get("concept")
            and not fr.get("dimension_concept")
        }
        filing_dim_seg = {
            (str(fr.get("parent_concept") or ""), str(fr.get("concept") or "")): fr.get(
                "segment_type"
            )
            for fr in filing_rows
            if isinstance(fr, dict)
            and fr.get("concept")
            and fr.get("dimension_concept")
        }
        stored_header_pairs = {
            (
                str(sr.get("parent_concept") or sr.get("parent") or ""),
                str(sr.get("concept") or ""),
            )
            for sr in stored_rows
            if isinstance(sr, dict)
            and str(sr.get("concept") or "").startswith("custom:")
        }
        header_rename_map: dict[tuple[str, str], tuple[str, str]] = {}
        # Custom line items the filing reports values for keep their name;
        # only grouping headers get a parent-specific *Segmentation name (D-167).
        concrete_custom = {
            str(fr.get("concept"))
            for fr in filing_rows
            if isinstance(fr, dict)
            and str(fr.get("concept") or "").startswith("custom:")
            and not fr.get("abstract")
            and not str(fr.get("concept")).endswith("Segmentation")
        }
        for r in parsed_rows:
            if not isinstance(r, dict):
                continue
            c = str(r.get("concept") or "")
            p = str(r.get("parent") or r.get("parent_concept") or "")
            if (
                c.startswith("custom:")
                and p
                and (p, c) not in stored_header_pairs
                and c not in concrete_custom
            ):
                p_lbl = filing_main_lbl.get(p) or ""
                if sec_presentation is not None or c in (
                    "custom:SegmentSegmentation",
                    "custom:CostSegmentSegmentation",
                    "custom:SGASegmentSegmentation",
                ):
                    new_c, new_lbl = build_parent_specific_segmentation_header(
                        p, p_lbl, c
                    )
                    header_rename_map[(p, c)] = (new_c, new_lbl)
                    r["concept"] = new_c
                    r["label"] = new_lbl
                elif p_lbl:
                    _, new_lbl = build_parent_specific_segmentation_header(p, p_lbl, c)
                    r["label"] = new_lbl

        for d in parsed_dims:
            if not isinstance(d, dict):
                continue
            dc = str(d.get("concept") or d.get("member") or "")
            pc = str(d.get("parent_concept") or d.get("parent") or "")
            ph = str(d.get("parent_header") or "")
            if pc and ph and (pc, ph) in header_rename_map:
                d["parent_header"] = header_rename_map[(pc, ph)][0]
            elif (
                pc
                and ph
                and ph.startswith("custom:")
                and (pc, ph) not in stored_header_pairs
                and sec_presentation is not None
            ):
                new_c, _ = build_parent_specific_segmentation_header(
                    pc, filing_main_lbl.get(pc), ph
                )
                d["parent_header"] = new_c
            elif pc and not ph and sec_presentation is not None:
                seg_t = d.get("segment_type") or filing_dim_seg.get((pc, dc))
                new_c, new_lbl = build_parent_specific_segmentation_header(
                    pc, filing_main_lbl.get(pc), seg_t
                )
                d["parent_header"] = new_c

        # Accumulate rows across calls (revision-safe).  An explicit removal
        # (remove_row) is honoured here too: re-proposing the same row must not
        # silently resurrect it (that caused remove→propose→remove thrash).
        # Re-adding a removed concept is done deliberately via move_row.
        removed = [s for s in (proposal.get("removed") or []) if isinstance(s, dict)]

        def _is_removed(concept: Any, parent: Any) -> bool:
            for spec in removed:
                if spec.get("concept") != concept:
                    continue
                spec_parent = spec.get("parent", spec.get("parent_concept"))
                if spec_parent is None or spec_parent == parent:
                    return True
            return False

        cur_rows = [
            dict(r) for r in (proposal.get("rows") or []) if isinstance(r, dict)
        ]
        row_index = {
            (r.get("parent"), r.get("concept")): i for i, r in enumerate(cur_rows)
        }
        for r in parsed_rows:
            if not isinstance(r, dict) or not r.get("concept"):
                continue
            if _is_removed(r.get("concept"), r.get("parent")):
                continue
            key = (r.get("parent"), r.get("concept"))
            if key in row_index:
                cur_rows[row_index[key]] = dict(r)
            else:
                row_index[key] = len(cur_rows)
                cur_rows.append(dict(r))
        proposal["rows"] = cur_rows

        # Accumulate dims across calls (revision-safe).
        cur_dims = [
            dict(d) for d in (proposal.get("dims") or []) if isinstance(d, dict)
        ]
        dim_index = {
            (
                d.get("parent_concept") or d.get("parent"),
                d.get("concept") or d.get("member"),
            ): i
            for i, d in enumerate(cur_dims)
        }
        for d in parsed_dims:
            if not isinstance(d, dict):
                continue
            c = d.get("concept") or d.get("member")
            if not c:
                continue
            if _is_removed(c, d.get("parent_concept") or d.get("parent")):
                continue
            key = (d.get("parent_concept") or d.get("parent"), c)
            if key in dim_index:
                cur_dims[dim_index[key]] = dict(d)
            else:
                dim_index[key] = len(cur_dims)
                cur_dims.append(dict(d))
        proposal["dims"] = cur_dims

        _build_preview()
        proposal["_preview_checked"] = True
        lint_report = _run_linter()

        row_concepts = {
            r.get("concept") for r in proposal["rows"] if isinstance(r, dict)
        }
        unknown = [
            c
            for c in row_concepts
            if c not in known_names and not str(c).startswith("custom:")
        ]
        status_note = (
            f" (note: unknown concepts {sorted(str(c) for c in unknown if c is not None)[:10]})"
            if unknown
            else ""
        )
        summary_line = f"Recorded and materialized {len(proposal['rows'])} row(s) and {len(proposal['dims'])} dim(s){status_note}."
        if lint_report.startswith("FINDINGS:"):
            return (
                f"{summary_line}\n{lint_report}\n"
                "Fix structural issues via move_row() / remove_row() / propose_hierarchy(), or call finalize_hierarchy() if done."
            )
        return f"OK — {summary_line} Structural check clean. Call finalize_hierarchy() now."

    @tool
    def move_row(row_json: JsonObject) -> str:
        """Re-parent / re-position ONE row or member — a MOVE, not an add.

        Pass {"concept": "...", "parent": "...", "position": N} (add
        "parent_concept"/"parent_header" for a dimensional member). Any earlier
        proposal entry for this concept is dropped first, so re-parenting never
        leaves a duplicate behind. Use this whenever you change a row's parent.
        """
        # validated by the tool schema (HAR-15b): already a list/dict
        parsed = loads_if_str(row_json)
        concept = parsed.get("concept") or parsed.get("member")
        if not concept:
            return "Error: 'concept' is required."
        parent = parsed.get("parent") or parsed.get("parent_concept")

        def _same(r: dict) -> bool:
            return (r.get("concept") or r.get("member")) == concept

        proposal["rows"] = [r for r in (proposal.get("rows") or []) if not _same(r)]
        proposal["dims"] = [d for d in (proposal.get("dims") or []) if not _same(d)]
        proposal["removed"] = [
            s for s in (proposal.get("removed") or []) if s.get("concept") != concept
        ]
        # If this concept is STORED under a different parent, exclude that stored
        # entry from the merge — this is a MOVE, not an extra copy.
        for s in stored_rows or []:
            if (s.get("concept") or s.get("member")) != concept:
                continue
            old_parent = s.get("parent_concept") or s.get("parent")
            if old_parent is not None and old_parent != parent:
                proposal.setdefault("removed", []).append(
                    {"concept": concept, "parent": old_parent}
                )

        spec = {k: v for k, v in parsed.items() if k != "member"}
        is_dim = bool(
            parsed.get("dimension")
            or parsed.get("parent_concept")
            or parsed.get("parent_header")
        )
        where = "dimensional members" if is_dim else "rows"
        (proposal["dims"] if is_dim else proposal["rows"]).append(spec)
        _build_preview()
        proposal["_preview_checked"] = True
        lint_report = _run_linter()
        if lint_report.startswith("FINDINGS:"):
            return f"Moved '{concept}' to parent={parent!r} in {where}.\n{lint_report}"
        return f"OK — '{concept}' moved to parent={parent!r} in {where}. Structural check clean. Call finalize_hierarchy() now."

    @tool
    def remove_row(row_json: JsonObject) -> str:
        """Remove ONE row or member from the tree (e.g. a spurious wrapper header).

        Pass {"concept": "<name>"} to remove every instance, or
        {"concept": "<name>", "parent": "<parent>"} to remove one instance.
        """
        # validated by the tool schema (HAR-15b): already a list/dict
        parsed = loads_if_str(row_json)
        concept = parsed.get("concept") or parsed.get("member")
        if not concept:
            return "Error: 'concept' is required."
        parent = parsed.get("parent") or parsed.get("parent_concept")

        def _keep(r: dict) -> bool:
            c = r.get("concept") or r.get("member")
            if c != concept:
                return True
            if parent is None:
                return False
            return (r.get("parent") or r.get("parent_concept")) != parent

        before = len(proposal.get("rows") or []) + len(proposal.get("dims") or [])
        proposal["rows"] = [r for r in (proposal.get("rows") or []) if _keep(r)]
        proposal["dims"] = [d for d in (proposal.get("dims") or []) if _keep(d)]
        after = len(proposal.get("rows") or []) + len(proposal.get("dims") or [])
        proposal.setdefault("removed", []).append(
            {"concept": concept}
            if parent is None
            else {"concept": concept, "parent": parent}
        )
        _build_preview()
        proposal["_preview_checked"] = True
        lint_report = _run_linter()
        if lint_report.startswith("FINDINGS:"):
            return (
                f"Removed {before - after} entr(y/ies) for '{concept}'.\n{lint_report}"
            )
        return f"OK — removed {before - after} entr(y/ies) for '{concept}'. Structural check clean."

    def _structural_findings(
        rows: list[dict], dims: list[dict], materialized: bool = True
    ) -> list[str]:
        """Structural critic.  Path-based checks run only when the rows carry
        materialised paths (``materialized``); path-free checks always run."""
        problems: list[str] = []
        all_items = [("row", r) for r in rows] + [("dim", d) for d in dims]

        # 1. Duplicate paths — rows AND dims (a dim under a line item can
        #    otherwise collide with a custom grouping header).
        by_path: dict[str, list[str]] = defaultdict(list)
        for kind, it in all_items:
            p = str(it.get("path") or "")
            if p and p != "555":
                by_path[p].append(f"{it.get('concept')}[{kind}]")
        for p, names in by_path.items():
            u = sorted(set(names))
            if len(u) > 1:
                problems.append(
                    f"path {p} is shared by {u} — move one of them with move_row()"
                )

        # 2. (path, order_key) collisions within a dimension class.
        by_pok: dict[tuple, list[str]] = defaultdict(list)
        for kind, it in all_items:
            p = str(it.get("path") or "")
            o = str(it.get("order_key") or "")
            if p and p != "555":
                by_pok[(p, o, kind)].append(str(it.get("concept")))
        for (p, o, kind), names in by_pok.items():
            u = sorted(set(names))
            if len(u) > 1:
                problems.append(f"collision path={p} order_key={o} ({kind}): {u}")

        row_names = {r.get("concept") for r in rows if r.get("concept")}

        # 3. Every parent must exist in the tree (known stored names count).
        for r in rows:
            par = r.get("parent")
            if par and par not in row_names and par not in known_names:
                problems.append(
                    f"{r.get('concept')}: parent '{par}' is not in the tree"
                )

        # 4. Whole-statement wrapper headers must not exist.
        for r in rows:
            c = str(r.get("concept") or "")
            if c.startswith("custom:") and any(
                w in c
                for w in ("ActivitiesSection", "Consolidation", "Statement", "CashFlow")
            ):
                problems.append(
                    f"{c}: whole-statement wrapper header — remove it with remove_row()"
                )

        # 5. A grouping header must hang under a real parent.
        for r in rows:
            c = str(r.get("concept") or "")
            if c.startswith("custom:") and not r.get("parent"):
                problems.append(
                    f"{c}: grouping header has parent=None — attach it under a real line item"
                )

        # 6. The same header name must not sit under several parents.
        hp: dict[str, set] = defaultdict(set)
        for r in rows:
            c = str(r.get("concept") or "")
            if c.startswith("custom:"):
                hp[c].add(str(r.get("parent")))
        for c, parents in hp.items():
            if len(parents) > 1:
                problems.append(
                    f"{c}: exists under multiple parents {sorted(parents)} — "
                    "keep one and remove/move the others"
                )

        # 7. Dims flat under a parent (>=3) without one grouping header.
        dp: dict[str, list[dict]] = defaultdict(list)
        for d in dims:
            pc = str(d.get("parent_concept") or d.get("parent") or "")
            if pc:
                dp[pc].append(d)
        for pc, ds in dp.items():
            if len(ds) >= 3 and not any(d.get("parent_header") for d in ds):
                problems.append(
                    f"{pc}: {len(ds)} dim members are flat — group them under one header"
                )

        # 8. A dim's parent_header must exist as a row.
        for d in dims:
            h = d.get("parent_header")
            if h and h not in row_names and h not in known_names:
                problems.append(
                    f"{d.get('concept')}: parent_header '{h}' is not in the tree"
                )

        # 9. Unplaced rows/dims (only meaningful once paths are materialised).
        if materialized:
            for kind, it in all_items:
                if not it.get("path"):
                    problems.append(
                        f"{it.get('concept')} [{kind}]: has no path (not placed)"
                    )

        # 10. Non-sequential order keys per parent.
        def _rk(ok: Any) -> int:
            r = 0
            for ch in str(ok or ""):
                r = r * 26 + (ord(ch) - 96)
            return r - 1

        bp: dict[Any, list[dict]] = defaultdict(list)
        for r in rows:
            if r.get("path") and str(r.get("path")) != "555":
                bp[r.get("parent")].append(r)
        for par, kids in bp.items():
            ranks = sorted(_rk(k.get("order_key")) for k in kids)
            if ranks != list(range(len(ranks))):
                problems.append(
                    f"children of {par or 'ROOT'}: order keys are not sequential "
                    f"{[k.get('order_key') for k in kids]}"
                )
        return problems

    def _finding_key(text: str) -> str:
        """A finding without its details, so the same defect matches across
        trees (the order-key list grows as rows are added)."""
        return text.split(" order keys are not sequential", 1)[0]

    stored_baseline: dict[str, set[str]] = {}

    def _stored_findings() -> set[str]:
        """Findings the stored tree has on its own (computed once).

        Stored rows are ground truth the agent must not redefine, so their
        defects are not the agent's to fix: reporting them made it spend
        every step on them and end with no result (PLTR income, 2026-12-09).
        """
        if "keys" not in stored_baseline:
            keys: set[str] = set()
            if stored_rows and materialize is not None:
                base_rows, base_dims = _merge_proposal_with_stored([], [])
                res = materialize(
                    base_rows,
                    base_dims,
                    stored_paths or {},
                    occupied_paths=set(occupied_paths or set()),
                    identity_paths=identity_paths or {},
                    identity_order_keys=identity_order_keys or {},
                )
                if res is not None:
                    s_rows, s_dims = res
                    keys = {
                        _finding_key(x) for x in _lint_problems(s_rows, s_dims, True)
                    }
            stored_baseline["keys"] = keys
        return stored_baseline["keys"]

    def _run_linter() -> str:
        # Materialise (side-effect free) so path checks see real paths/order_keys.
        rows = [r for r in proposal.get("rows") or [] if isinstance(r, dict)]
        dims = [d for d in proposal.get("dims") or [] if isinstance(d, dict)]
        materialized = False
        res = _materialize_tree()
        if res is not None:
            rows, dims = res
            materialized = True
        problems = _lint_problems(rows, dims, materialized)
        if stored_rows:
            known = _stored_findings()
            problems = [x for x in problems if _finding_key(x) not in known]
        if not problems:
            return "OK — no structural issues found."
        return "FINDINGS:\n" + "\n".join(f"  - {x}" for x in problems)

    def _lint_problems(rows: list, dims: list, materialized: bool) -> list[str]:
        """Every structural and blueprint finding for one materialised tree."""
        problems = _structural_findings(rows, dims, materialized)

        # Blueprint/era checks that need no paths.
        for r in rows:
            c = str(r.get("concept") or "")
            p = str(r.get("path") or "")
            # Only income/balance-sheet primaries must be roots; in the cash-flow
            # statement NetIncomeLoss etc. legitimately nest under the activities.
            if (
                statement_type in ("income", "balancesheet")
                and p
                and p != "555"
                and "." in p
                and looks_primary(c)
            ):
                problems.append(f"{c}: primary line seems nested at path '{p}'")
            parent = str(r.get("parent") or "")
            if parent == "us-gaap:NetIncomeLoss" and (
                "Depreciation" in c or "IncreaseDecrease" in c or "Noncash" in c
            ):
                problems.append(
                    f"{c}: cash-flow adjustments belong under "
                    "us-gaap:NetCashProvidedByUsedInOperatingActivities, not NetIncomeLoss"
                )
        stored_headers = {
            str(r.get("concept"))
            for r in stored_rows
            if str(r.get("concept", "")).startswith("custom:")
        }
        for r in rows:
            c = str(r.get("concept", ""))
            if c.startswith("custom:") and stored_headers and c not in stored_headers:
                q = c.split(":")[-1].lower()
                similar = [
                    sh
                    for sh in stored_headers
                    if q[:5] in sh.lower() or sh.lower()[:5] in q
                ]
                if similar:
                    problems.append(
                        f"{c}: stored hierarchy already has '{similar[0]}'. Reuse existing header name to prevent duplicate grouping rows."
                    )
        return problems

    def _build_preview() -> tuple[list, list] | None:
        """Encode the proposal AND freeze it as the agent-checked payload."""
        res = _materialize_tree()
        if res is None:
            return None
        rows, dims = res
        proposal["_preview"] = {"rows": rows, "dims": dims}
        return rows, dims

    def _materialize_tree() -> tuple[list, list] | None:
        """Encode the proposal — side-effect free (does NOT set _preview)."""
        if materialize is None:
            return None
        merge_targets = {
            m.get("same_as")
            for m in (proposal.get("merges") or {}).values()
            if isinstance(m, dict) and m.get("same_as")
        }
        reserved = set(occupied_paths or set())
        for t in merge_targets:
            tp = (stored_paths or {}).get(str(t))
            if tp:
                reserved.discard(str(tp))
        # Merge the agent's accumulated proposal with the stored tree (a no-op
        # on fresh seed), THEN encode — so omitted stored rows are retained and
        # a partial revision can never shrink the tree.
        base_rows, base_dims = _merge_proposal_with_stored(
            proposal.get("rows") or [], proposal.get("dims") or []
        )
        return materialize(
            base_rows,
            base_dims,
            stored_paths or {},
            occupied_paths=reserved,
            identity_paths=identity_paths or {},
            identity_order_keys=identity_order_keys or {},
        )

    from gotham.harness.tools.builtin import (
        build_adk_exit_loop_tool,
        wrap_custom_function_tool,
    )

    proposal["_context_dump"] = (
        _format_hierarchy_diff() if stored_rows else _format_filing_hierarchy()
    )
    proposal["_sec_pres_dump"] = _format_sec_presentation_tree()

    adk_exit_loop = build_adk_exit_loop_tool(proposal)

    if no_new_concept:
        raw_tools = [
            decide_mapping,
            adk_exit_loop,
        ]
    elif not stored_rows:
        raw_tools = [
            propose_hierarchy,
            move_row,
            remove_row,
            adk_exit_loop,
        ]
    else:
        raw_tools = [
            decide_mapping,
            propose_hierarchy,
            move_row,
            remove_row,
            adk_exit_loop,
        ]
    return [wrap_custom_function_tool(t) for t in raw_tools]


PRIMARY_PREFIXES = (
    "Revenue",
    "Sales",
    "CostOf",
    "CostsAndExpenses",
    "GrossProfit",
    "OperatingExpenses",
    "OperatingIncomeLoss",
    "NonoperatingIncomeExpense",
    "IncomeLossFromContinuingOperations",
    "IncomeTaxExpenseBenefit",
    "NetIncomeLoss",
    "EarningsPerShare",
    "WeightedAverageNumberOf",
    "Assets",
    "Liabilities",
    "StockholdersEquity",
    "NetCashProvidedByUsedIn",
)
_PRIMARY_PREFIXES = PRIMARY_PREFIXES


def looks_primary(concept: str) -> bool:
    local = str(concept or "").split(":")[-1]
    return local.startswith(PRIMARY_PREFIXES)


_looks_primary = looks_primary
