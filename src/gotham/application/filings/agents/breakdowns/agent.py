"""Revenue & Cost-of-Revenue dimensional breakdown guarantee node.

Runs immediately after ``normalize_bundle`` (and before ``hierarchy_agent``) on
the ``income`` statement bundle to make sure NO Revenue or Cost-of-Revenue
dimensional breakdown (product/service, segment, geography, customer/channel) is
ever missed when XBRL omits or fails to tag a disaggregation/footnote table:

1. Identifies the primary Revenue and Cost of Revenue line items on the income
   bundle.
2. Audits dimensional coverage against BOTH:
   - Previously stored non-polluted Revenue / Cost-of-Revenue dimensional
     members in MongoDB (``normalized_concepts_*``), and
   - Candidate disaggregation / segment / geographic / cost-of-revenue tables
     present in the SEC ``.htm`` filing.
3. If any stored breakdown member is missing OR the HTML filing contains
   uncaptured Revenue / Cost-of-Revenue breakdown tables, invokes a focused ADK
   HTML Breakdown Recovery Agent (``run_agent_loop``) using ``list_html_tables``,
   ``find_html_table_by_value``, and ``read_html_table``.
4. Injects validated recovered breakdowns directly into ``bundle.concepts``
   (``dimensional_facts``) and ``bundle.dimensional_concepts`` so
   ``hierarchy_agent``, ``validate``, and ``persist`` place and store them
   automatically.
"""

from __future__ import annotations

import json
import logging
import math
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from gotham.harness.tools.schema import JsonArray, Tool, loads_if_str

from gotham.harness.loop.filings_loop import run_agent_loop
from gotham.harness.tracing.hooks import report_call
from gotham.application.filings.tools.html_table import (
    _index_html_tables,
    build_html_table_tools,
    load_filing_html,
)

logger = logging.getLogger(__name__)

_REVENUE_CONCEPTS = frozenset(
    {
        "Revenues",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "SalesRevenueNet",
        "SalesRevenueGoodsNet",
        "SalesRevenueServicesNet",
        "RegulatedAndUnregulatedOperatingRevenue",
        "RevenueFromContractWithCustomerAndLease",
        "RealEstateRevenueNet",
        "HealthcareOrganizationRevenue",
        "OilAndGasRevenue",
        "ElectricUtilityRevenue",
    }
)

_COST_CONCEPTS = frozenset(
    {
        "CostOfRevenue",
        "CostOfGoodsAndServicesSold",
        "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",
        "CostOfGoodsSold",
        "CostOfServices",
        "DirectOperatingCosts",
    }
)

_AXIS_BY_SEGMENT_TYPE = {
    "product_service": ("srt:ProductOrServiceAxis", "ProductOrServiceAxis"),
    "business": (
        "us-gaap:StatementBusinessSegmentsAxis",
        "StatementBusinessSegmentsAxis",
    ),
    "geographic": ("srt:StatementGeographicalAxis", "StatementGeographicalAxis"),
    "customer": ("us-gaap:ConcentrationRiskByTypeAxis", "ConcentrationRiskByTypeAxis"),
    "channel": ("custom:SalesChannelAxis", "SalesChannelAxis"),
    "other": ("custom:DisaggregationAxis", "DisaggregationAxis"),
}

_REV_TABLE_RX = re.compile(
    r"disaggregat|revenue\s+by|revenues\s+by|net\s+sales\s+by|sales\s+by|"
    r"segment\s+(?:information|results|revenue|net\s+sales|disaggregat)|"
    r"geographic|products?\s+and\s+services?",
    re.IGNORECASE,
)

# A cost breakdown sums its parts into a total row. A lone "Cost of revenue"
# line (income statement, stock-comp or MD&A tables) is not a breakdown: those
# matches started the agent on PLTR, which has none, and it ran out of steps.
# A section heading such as "Cost of Revenue and Gross Profit" (MD&A) is not
# one either; only a title that says "... by ..." names a split.
_COST_BREAKDOWN_TITLE_RX = re.compile(
    r"(?:cost\s+of\s+(?:revenue|revenues|sales|goods|products?|services?)|gross\s+margin)"
    r"\s+by\b",
    re.IGNORECASE,
)

_COST_TOTAL_ROW_RX = re.compile(
    r"^\s*total\s+cost\s+of\s+(?:revenue|revenues|sales|goods|products?|services?)",
    re.IGNORECASE,
)

_BREAKDOWN_RECOVERY_SYSTEM = """You are the SEC Revenue & Cost-of-Revenue Breakdown Recovery Agent.

Your sole mission is 100% completeness of Revenue and Cost of Revenue dimensional breakdowns
for the target reporting period in this SEC filing. Never miss any revenue dimension
(product/service, business segment, geographic region, customer/channel) or any cost of
revenue / cost of sales breakdown that appears in the SEC HTML filing!

Workflow:
1. Use `find_html_table_by_value` with the exact Total Revenue or Total Cost of Revenue value
   (and/or `read_html_table` on the candidate tables listed in the prompt) to inspect the
   Disaggregation of Revenue, Segment Reporting, Geographic, and Cost of Sales tables.
2. Verify the table's scale header ("in millions" -> unit_multiplier=1000000,
   "in thousands" -> unit_multiplier=1000, "in billions" -> unit_multiplier=1000000000,
   exact dollars -> unit_multiplier=1) and ensure you read the exact target reporting period
   column (e.g. Three Months Ended for 10-Q, Fiscal Year Ended for 10-K — NEVER 6M/9M YTD for a
   3M 10-Q column!).
3. For each missing Revenue or Cost of Revenue breakdown dimension, call `submit_breakdown_rows`
   once per (parent_role, segment_type):
   - Reuse the EXACT stored member tag if a matching stored member is listed in the prompt!
   - Otherwise create a clean CamelCase tag like `custom:CloudServicesMember` or `custom:AmericasMember`.
   - Never submit "Total" rows or rows that are ALREADY listed under "Already extracted from XBRL".
   - If a breakdown genuinely does not exist in the filing HTML, do NOT fabricate numbers — simply
     call `finalize_breakdown_recovery`.
4. Call `finalize_breakdown_recovery` once all missing breakdowns are submitted (or confirmed absent).
"""


def _norm_label(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def _find_primary_concept_item(
    concepts: List[Dict[str, Any]],
    family: str,
) -> Optional[Dict[str, Any]]:
    """Find the top-level Revenue or Cost of Revenue concrete item on the income bundle."""
    target_locals = _REVENUE_CONCEPTS if family == "revenue" else _COST_CONCEPTS
    candidates = []
    for it in concepts or []:
        if not isinstance(it, dict) or it.get("abstract") or it.get("value") is None:
            continue
        c_name = str(it.get("concept") or "")
        local = c_name.split(":")[-1]
        lbl = str(it.get("label") or "").lower()
        score = 0
        if local in target_locals:
            score += 10
        elif (
            family == "revenue"
            and ("revenue" in lbl or "net sales" in lbl)
            and "cost" not in lbl
            and "deferred" not in lbl
        ):
            score += 4
        elif family == "cost_of_revenue" and (
            "cost of revenue" in lbl or "cost of sales" in lbl or "cost of goods" in lbl
        ):
            score += 4
        if score > 0:
            # Prefer root-level (largest magnitude) total line
            candidates.append((score, abs(float(it["value"])), it))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return candidates[0][2]


def _load_stored_rev_cost_members(
    norm_service: Any,
    cik: str,
    form_type: str,
    rev_concept: Optional[str],
    cost_concept: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Load stored non-polluted Revenue & Cost-of-Revenue dimensional concepts from MongoDB."""
    rev_stored: List[Dict[str, Any]] = []
    cost_stored: List[Dict[str, Any]] = []
    if norm_service is None or not cik:
        return rev_stored, cost_stored
    try:
        from gotham.domain.concepts.row_identity import (
            is_polluted_path,
        )

        getter = getattr(norm_service, "_get_concept_repo_by_form_type", None)
        if not callable(getter):
            return rev_stored, cost_stored
        repo = getter(form_type or "10-K")
        coll = getattr(repo, "collection", None)
        if coll is None:
            return rev_stored, cost_stored

        docs = list(
            coll.find(
                {
                    "cik": cik,
                    "statement_type": "income",
                    "dimension_concept": True,
                }
            )
        )
        for d in docs:
            if not isinstance(d, dict) or is_polluted_path(d.get("path")):
                continue
            parent = str(d.get("parent_concept") or d.get("concept_name") or "")
            p_local = parent.split(":")[-1]
            if (rev_concept and parent == rev_concept) or p_local in _REVENUE_CONCEPTS:
                rev_stored.append(d)
            elif (cost_concept and parent == cost_concept) or p_local in _COST_CONCEPTS:
                cost_stored.append(d)
    except Exception as exc:  # noqa: BLE001 — best-effort DB read
        logger.debug(
            "revenue_cost_breakdowns: could not load stored dim members: %s", exc
        )
    return rev_stored, cost_stored


def _extracted_member_keys(
    parent_item: Optional[Dict[str, Any]],
    bundle_dims: List[Dict[str, Any]],
) -> Tuple[set[str], set[str], set[str]]:
    """Return ``(member_qnames, member_locals, normalized_labels)`` already extracted."""
    qnames: set[str] = set()
    locals_set: set[str] = set()
    labels: set[str] = set()
    p_concept = str((parent_item or {}).get("concept") or "")
    for d in bundle_dims or []:
        if not isinstance(d, dict):
            continue
        if (
            p_concept
            and d.get("parent_concept") != p_concept
            and d.get("container_concept") != p_concept
        ):
            continue
        c = str(d.get("concept") or "")
        if c:
            qnames.add(c)
            locals_set.add(c.split(":")[-1].lower())
        lbl = _norm_label(d.get("label"))
        if lbl:
            labels.add(lbl)
    for df in (parent_item or {}).get("dimensional_facts") or []:
        if not isinstance(df, dict):
            continue
        for det in (df.get("dimension_details") or {}).values():
            if isinstance(det, dict):
                mq = str(det.get("member_qname") or "")
                if mq:
                    qnames.add(mq)
                    locals_set.add(mq.split(":")[-1].lower())
                ml = _norm_label(
                    det.get("member_label") or det.get("member_local_name")
                )
                if ml:
                    labels.add(ml)
    return qnames, locals_set, labels


def _find_missing_stored_members(
    stored: List[Dict[str, Any]],
    ext_qnames: set[str],
    ext_locals: set[str],
    ext_labels: set[str],
) -> List[Dict[str, Any]]:
    missing = []
    for d in stored:
        c = str(d.get("concept") or "")
        aliases = [str(a) for a in (d.get("aliases") or []) if a]
        all_names = [c] + aliases
        if any(
            n in ext_qnames or n.split(":")[-1].lower() in ext_locals
            for n in all_names
            if n
        ):
            continue
        lbl = _norm_label(d.get("label"))
        if lbl and lbl in ext_labels:
            continue
        missing.append(d)
    return missing


def _find_candidate_html_tables(
    html_text: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Scan HTML tables for Revenue and Cost-of-Revenue breakdown candidates."""
    if not html_text:
        return [], []
    try:
        entries, _ = _index_html_tables(html_text)
    except Exception:
        return [], []

    rev_tables = []
    cost_tables = []
    for e in entries:
        rows = e.get("rows") or []
        preview = " ".join(" ".join(r[:4]) for r in rows[:4])
        haystack = f"{e.get('title') or ''} {preview}"
        if _REV_TABLE_RX.search(haystack):
            rev_tables.append(e)
        if _COST_BREAKDOWN_TITLE_RX.search(str(e.get("title") or "")) or any(
            r and _COST_TOTAL_ROW_RX.search(str(r[0])) for r in rows
        ):
            cost_tables.append(e)
    return rev_tables[:12], cost_tables[:10]


def make_revenue_cost_breakdown_node(
    norm_service: Any,
    *,
    chat_llm: Any = None,
    on_event: Any = None,
) -> Callable[[dict], dict]:
    """Build the ADK Revenue & Cost-of-Revenue breakdown guarantee node."""

    def revenue_cost_breakdown_node(state: dict) -> dict:
        bundles = state.get("bundles") or []
        income_bundle = next(
            (b for b in bundles if getattr(b, "statement_type", None) == "income"),
            None,
        )
        if income_bundle is None:
            return state

        concepts = list(getattr(income_bundle, "concepts", None) or [])
        bundle_dims = list(getattr(income_bundle, "dimensional_concepts", None) or [])

        rev_item = _find_primary_concept_item(concepts, "revenue")
        cost_item = _find_primary_concept_item(concepts, "cost_of_revenue")
        if rev_item is None and cost_item is None:
            return state

        cik = str(state.get("cik") or getattr(income_bundle, "company_cik", "") or "")
        ticker = str(state.get("ticker") or cik or "?")
        form_type = str(
            state.get("form_type") or getattr(income_bundle, "form_type", "") or "10-K"
        )
        accession = str(
            state.get("accession_number")
            or getattr(income_bundle, "accession_number", "")
            or ""
        )
        no_new_concept = bool(state.get("no_new_concept"))

        rev_concept = str(rev_item["concept"]) if rev_item else None
        cost_concept = str(cost_item["concept"]) if cost_item else None

        rev_stored, cost_stored = _load_stored_rev_cost_members(
            norm_service, cik, form_type, rev_concept, cost_concept
        )

        rev_ext_q, rev_ext_l, rev_ext_lbl = _extracted_member_keys(
            rev_item, bundle_dims
        )
        cost_ext_q, cost_ext_l, cost_ext_lbl = _extracted_member_keys(
            cost_item, bundle_dims
        )

        missing_rev_stored = _find_missing_stored_members(
            rev_stored, rev_ext_q, rev_ext_l, rev_ext_lbl
        )
        missing_cost_stored = _find_missing_stored_members(
            cost_stored, cost_ext_q, cost_ext_l, cost_ext_lbl
        )

        # Load HTML text (from state or local cache)
        html_text = state.get("html_text")
        if not html_text and accession:
            html_text = load_filing_html(
                accession_number=accession,
                ticker=ticker,
                html_dir=state.get("html_dir"),
            )

        rev_html_tables, cost_html_tables = _find_candidate_html_tables(html_text)

        rev_dim_count = len((rev_item or {}).get("dimensional_facts") or [])
        cost_dim_count = len((cost_item or {}).get("dimensional_facts") or [])

        def _missing_members_mentioned_in_tables(
            missing_docs: List[Dict[str, Any]], tables: List[Dict[str, Any]]
        ) -> bool:
            if not missing_docs:
                return False
            if not tables:
                return False
            table_blob = " ".join(
                f"{t.get('title') or ''} "
                + " ".join(" ".join(str(c) for c in r) for r in (t.get("rows") or []))
                for t in tables
            ).lower()
            table_words = set(re.findall(r"[a-z0-9]+", table_blob))
            table_norm = _norm_label(table_blob)
            generic = {
                "member",
                "axis",
                "domain",
                "segment",
                "segments",
                "operating",
                "revenue",
                "revenues",
                "cost",
                "sales",
                "geographic",
                "concentration",
                "risk",
                "country",
                "custom",
                "total",
                "other",
            }
            for doc in missing_docs:
                lbl_raw = str(doc.get("label") or "").strip()
                lbl_norm = _norm_label(lbl_raw)
                if len(lbl_norm) >= 3 and lbl_norm in table_norm:
                    return True
                for w in re.findall(r"[a-z0-9]+", lbl_raw.lower()):
                    if len(w) >= 3 and w not in generic and w in table_words:
                        return True
                for cname in [doc.get("concept"), *(doc.get("aliases") or [])]:
                    if not cname:
                        continue
                    local = str(cname).split(":")[-1]
                    for part in re.findall(
                        r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\W|$)", local
                    ):
                        pw = part.lower()
                        if len(pw) >= 3 and pw not in generic and pw in table_words:
                            return True
            return False

        rev_missing_in_html = (
            bool(missing_rev_stored)
            if rev_dim_count < 2 or not html_text
            else _missing_members_mentioned_in_tables(
                missing_rev_stored, rev_html_tables
            )
        )
        cost_missing_in_html = (
            bool(missing_cost_stored)
            if cost_dim_count == 0 or not html_text
            else _missing_members_mentioned_in_tables(
                missing_cost_stored, cost_html_tables
            )
        )

        # Decide whether AI HTML/footnote recovery is needed
        need_rev = bool(
            rev_item is not None
            and (
                rev_missing_in_html
                or (not no_new_concept and rev_dim_count < 2 and rev_html_tables)
            )
        )
        need_cost = bool(
            cost_item is not None
            and (
                cost_missing_in_html
                or (not no_new_concept and cost_dim_count == 0 and cost_html_tables)
            )
        )

        if not (need_rev or need_cost):
            return state

        if not html_text:
            logger.info(
                "rev_cost_breakdown %s: missing breakdowns detected (rev_missing=%d, cost_missing=%d) "
                "but no HTML filing text available — skipping HTML agent recovery",
                ticker,
                len(missing_rev_stored),
                len(missing_cost_stored),
            )
            return state

        logger.info(
            "rev_cost_breakdown %s: need_rev=%s need_cost=%s; candidate tables "
            "rev=%s cost=%s; html %d chars",
            ticker,
            need_rev,
            need_cost,
            [t.get("table_id", t.get("index")) for t in rev_html_tables],
            [t.get("table_id", t.get("index")) for t in cost_html_tables],
            len(html_text or ""),
        )
        report_call(
            f"  [rev/cost]  recovering breakdowns from SEC HTML "
            f"(rev_xbrl={rev_dim_count}, cost_xbrl={cost_dim_count}, "
            f"missing_stored={len(missing_rev_stored) + len(missing_cost_stored)})"
        )

        stored_allowed_rev = {
            str(d.get("concept")) for d in rev_stored if d.get("concept")
        }
        stored_allowed_cost = {
            str(d.get("concept")) for d in cost_stored if d.get("concept")
        }
        recovered_summary: List[Dict[str, Any]] = []

        def submit_breakdown_rows(
            parent_role: str,
            segment_type: str = "product_service",
            unit_multiplier: float = 1.0,
            rows_json: JsonArray | None = None,
        ) -> str:
            """Submit recovered Revenue or Cost-of-Revenue dimensional breakdown rows."""
            role_key = re.sub(r"[\s\-]+", "_", str(parent_role or "").strip().lower())
            # The model may name the line by its tag (e.g. PLTR's
            # 'us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax').
            tag = str(parent_role or "").strip()
            if rev_item and tag == str(rev_item.get("concept")):
                role_key = "revenue"
            elif cost_item and tag == str(cost_item.get("concept")):
                role_key = "cost_of_revenue"
            if role_key in (
                "revenue",
                "revenues",
                "sales",
                "net_sales",
                "total_revenue",
                "total_revenues",
                "total_net_sales",
            ):
                target_item = rev_item
                ext_q, ext_l, ext_lbl = rev_ext_q, rev_ext_l, rev_ext_lbl
                allowed_stored = stored_allowed_rev
                role_norm = "revenue"
            elif role_key in (
                "cost_of_revenue",
                "cost_of_revenues",
                "cost_of_sales",
                "cogs",
                "cost",
                "total_cost_of_revenue",
                "total_cost_of_sales",
                "total_cost",
            ):
                target_item = cost_item
                ext_q, ext_l, ext_lbl = cost_ext_q, cost_ext_l, cost_ext_lbl
                allowed_stored = stored_allowed_cost
                role_norm = "cost_of_revenue"
            else:
                return f"Error: parent_role must be 'revenue' or 'cost_of_revenue' (got {parent_role!r})."

            if target_item is None:
                return f"Error: no {role_norm} line item exists on this income bundle."

            seg = str(segment_type or "product_service").strip().lower()
            axis_qname, axis_local = _AXIS_BY_SEGMENT_TYPE.get(
                seg, _AXIS_BY_SEGMENT_TYPE["other"]
            )

            try:
                rows = loads_if_str(rows_json or [])
            except json.JSONDecodeError as exc:
                return f"Invalid rows_json: {exc}"
            if not isinstance(rows, list) or not rows:
                return "Error: rows_json must be a non-empty JSON array."

            try:
                mult = float(unit_multiplier)
            except (TypeError, ValueError):
                return "Error: unit_multiplier must be a positive finite number."
            if not math.isfinite(mult) or mult <= 0:
                return "Error: unit_multiplier must be a positive finite number."
            p_concept = str(target_item["concept"])
            p_val = float(target_item["value"])
            p_period = (
                target_item.get("period")
                or (getattr(income_bundle, "reporting_period", None) or {}).get(
                    "period_date"
                )
                or ""
            )

            # Pre-commit scale guard: reject double-scaled or impossible rows before mutating bundle
            if p_val != 0:
                abs_parent = abs(p_val)
                for row in rows:
                    if not isinstance(row, dict) or row.get("value") is None:
                        continue
                    try:
                        rv = float(row["value"])
                    except (TypeError, ValueError):
                        continue
                    sv = rv * mult
                    if abs(sv) > abs_parent * 1.15:
                        if mult > 1.0 and abs(rv) <= abs_parent * 1.15:
                            return (
                                f"Error: double-scaling rejected — row {row.get('label')!r} has value={rv:,.0f} "
                                f"which is already in full units; multiplying by unit_multiplier={mult:,.0f} "
                                f"gives {sv:,.0f} vs {role_norm} total {p_val:,.0f}. "
                                f"Nothing was added — resubmit with unit_multiplier=1.0."
                            )
                        return (
                            f"Error: scale rejected — row {row.get('label')!r} scaled value ({sv:,.0f}) "
                            f"exceeds {role_norm} total ({p_val:,.0f}). "
                            f"Nothing was added — verify unit_multiplier and target period column."
                        )

            added_here = 0
            skipped_dup = 0
            skipped_new = 0
            sum_vals = 0.0

            target_item.setdefault("dimensional_facts", [])

            for row in rows:
                if not isinstance(row, dict):
                    continue
                lbl = re.sub(
                    r"\s*\(derived:[^)]*\)", "", str(row.get("label") or "")
                ).strip()
                raw_v = row.get("value")
                if not lbl or raw_v is None:
                    continue
                try:
                    val = float(raw_v) * mult
                except (TypeError, ValueError):
                    continue

                member_tag = str(row.get("member") or "").strip()
                if not member_tag:
                    clean = "".join(
                        w.capitalize() for w in re.split(r"[^a-zA-Z0-9]+", lbl) if w
                    )
                    member_tag = f"custom:{clean}Member"
                if ":" not in member_tag:
                    member_tag = f"custom:{member_tag}"

                if no_new_concept and member_tag not in allowed_stored:
                    skipped_new += 1
                    continue

                m_local = member_tag.split(":")[-1]
                nlbl = _norm_label(lbl)
                if (
                    member_tag in ext_q
                    or m_local.lower() in ext_l
                    or (nlbl and nlbl in ext_lbl)
                ):
                    skipped_dup += 1
                    continue

                dim_fact = {
                    "concept_name": p_concept,
                    "label": lbl,
                    "fact_label": lbl,
                    "value": val,
                    "period": p_period,
                    "unit_id": target_item.get("unit") or "USD",
                    "dimensions": {axis_local: m_local},
                    "dimension_details": {
                        axis_local: {
                            "type": "explicit_enhanced",
                            "axis_qname": axis_qname,
                            "member_qname": member_tag,
                            "member_local_name": m_local,
                            "member_label": lbl,
                            "axis_local_name": axis_local,
                            "source": "html_breakdown_agent",
                        }
                    },
                    "has_dimensions": True,
                    "source": "html_breakdown_agent",
                }
                target_item["dimensional_facts"].append(dim_fact)
                income_bundle.dimensional_concepts.append(
                    {
                        "parent_concept": p_concept,
                        "container_concept": p_concept,
                        "segment_type": seg,
                        "concept": member_tag,
                        "label": lbl,
                        "dimension_data": dim_fact,
                    }
                )
                ext_q.add(member_tag)
                ext_l.add(m_local.lower())
                if nlbl:
                    ext_lbl.add(nlbl)
                sum_vals += val
                added_here += 1
                recovered_summary.append(
                    {
                        "parent_role": role_norm,
                        "parent_concept": p_concept,
                        "segment_type": seg,
                        "member": member_tag,
                        "label": lbl,
                        "value": val,
                    }
                )

            msg = f"OK — added {added_here} {role_norm}/{seg} breakdown(s)"
            if skipped_dup:
                msg += f" (skipped {skipped_dup} already extracted)"
            if skipped_new:
                msg += f" (skipped {skipped_new} unstored under --no-new-concept)"
            if added_here > 0 and p_val != 0:
                rel_diff = abs(abs(sum_vals) - abs(p_val)) / abs(p_val)
                if rel_diff > 0.05:
                    msg += (
                        f". NOTE: submitted sum ({sum_vals:,.0f}) differs from {role_norm} total "
                        f"({p_val:,.0f}) by {rel_diff:.1%} — verify scale/unit_multiplier or remaining rows."
                    )
            return msg

        html_tools = build_html_table_tools(
            html_text=html_text,
            accession_number=accession,
            ticker=ticker,
        )
        submit_tool = Tool.from_function(
            func=submit_breakdown_rows,
            name="submit_breakdown_rows",
            description="Submit recovered Revenue or Cost-of-Revenue dimensional breakdown rows from an SEC HTML table.",
        )
        tools = list(html_tools) + [submit_tool]

        rp = getattr(income_bundle, "reporting_period", None) or {}
        period_desc = (
            f"FY{rp.get('fiscal_year')} Q{rp.get('quarter')} (ended {rp.get('period_date')})"
            if rp.get("quarter")
            else f"FY{rp.get('fiscal_year')} Annual (ended {rp.get('period_date')})"
        )

        prompt_parts = [
            f"Company: {ticker} (CIK {cik}) | Form: {form_type} | Target Period: {period_desc}",
        ]
        if rev_item:
            prompt_parts.append(
                f"Total Revenue: {rev_item['concept']} | {rev_item.get('label')} = {rev_item['value']:,.0f}"
                f" (already extracted XBRL dims: {sorted(rev_ext_q) or 'NONE'})"
            )
        if cost_item:
            prompt_parts.append(
                f"Total Cost of Revenue: {cost_item['concept']} | {cost_item.get('label')} = {cost_item['value']:,.0f}"
                f" (already extracted XBRL dims: {sorted(cost_ext_q) or 'NONE'})"
            )
        if missing_rev_stored:
            prompt_parts.append(
                "MISSING stored Revenue breakdown members (reuse exact tags if present in HTML):\n"
                + "\n".join(
                    f"  - {d.get('concept')} | {d.get('label')}"
                    for d in missing_rev_stored[:30]
                )
            )
        if missing_cost_stored:
            prompt_parts.append(
                "MISSING stored Cost of Revenue breakdown members (reuse exact tags if present in HTML):\n"
                + "\n".join(
                    f"  - {d.get('concept')} | {d.get('label')}"
                    for d in missing_cost_stored[:30]
                )
            )
        if rev_html_tables:
            prompt_parts.append(
                "Candidate Revenue breakdown HTML tables:\n"
                + "\n".join(
                    f"  - table_id={t.get('table_id', t.get('index', '?'))}: {str(t.get('title') or '')[:100]}"
                    for t in rev_html_tables[:8]
                )
            )
        if cost_html_tables:
            prompt_parts.append(
                "Candidate Cost of Revenue breakdown HTML tables:\n"
                + "\n".join(
                    f"  - table_id={t.get('table_id', t.get('index', '?'))}: {str(t.get('title') or '')[:100]}"
                    for t in cost_html_tables[:6]
                )
            )
        if no_new_concept:
            prompt_parts.append(
                "IMPORTANT: --no-new-concept is ACTIVE — only submit rows matching the exact stored member tags above."
            )

        try:
            run_agent_loop(
                _BREAKDOWN_RECOVERY_SYSTEM,
                "\n\n".join(prompt_parts),
                tools,
                ticker=ticker,
                finalize_name="finalize_breakdown_recovery",
                finalize_description="Call once all missing Revenue and Cost-of-Revenue breakdowns have been submitted or confirmed absent.",
                chat_llm=chat_llm,
                on_event=on_event,
                max_steps=8,
                role="rev_cost_breakdown",
            )
        except Exception as exc:  # noqa: BLE001 — never fail the filing over optional HTML recovery
            logger.warning("rev_cost_breakdown agent failed for %s: %s", ticker, exc)

        if recovered_summary:
            report_call(
                f"  [rev/cost]  ✓ recovered {len(recovered_summary)} missing Revenue/Cost breakdown(s) from SEC HTML"
            )
            logger.info(
                "rev_cost_breakdown %s: recovered %d breakdown(s) from SEC HTML",
                ticker,
                len(recovered_summary),
            )

        return {
            **state,
            "recovered_breakdowns": recovered_summary,
        }

    return revenue_cost_breakdown_node
