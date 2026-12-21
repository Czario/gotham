"""Automatic Q4 calculation from Annual (10-K / 20-F) and Q1–Q3 data.

Whenever an annual filing is persisted (or when Q1–Q3 finish persisting for a
fiscal year whose annual data is already stored), this module computes Q4 values
into ``concept_values_quarterly``:
  - Balance Sheet: point-in-time at fiscal year end (Q4 = Annual).
  - Income & Cash Flow: Q4 = Annual - (Q1 + Q2 + Q3) for every concept where
    Annual, Q1, Q2, and Q3 are all present (with share counts kept as Annual).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from gotham.application.xbrl_ingest.cash_flow_lines import add_cash_flow_lines
from gotham.domain.concepts.line_survivors import load_survivor_map, survivor
from gotham.domain.concepts.row_identity import ancestor_paths, owner_row_of
from gotham.domain.earnings.deaccumulate import q4_from_annual
from gotham.domain.statements.concept_kind import (
    ConceptKind,
    classify,
    eps_inputs,
    q4_eps,
    q4_weighted_shares,
)
from gotham.domain.statements.derivation import (
    NOT_REPORTED,
    derivation,
    evidence_of,
    is_balance,
)


# The reason a revised input gives; a derived Q4 inherits it (D-150).
_REASON_KEYS = (
    "revision_type",
    "verification_status",
    "evidence_type",
    "evidence_text",
    "evidence_accession",
    "evidence_filing_date",
    "llm_verified",
)


def _reason_of_inputs(*infos: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The reason of the first revised input that has one; the annual first."""
    for info in infos:
        if isinstance(info, dict) and info.get("revision_type"):
            return {k: info[k] for k in _REASON_KEYS if k in info}
    return {}


_EARNINGS_FORMS = ("8-K", "6-K", "8-K/A", "6-K/A")

_LEGACY_CALC_Q4_NOTES = (
    "Q4 calculated from annual 10-K minus Q1-Q3",
    "Q4 = annual value (point-in-time concept)",
)

_CASH_BALANCE_TAGS = frozenset(
    {
        "cashandcashequivalentsatcarryingvalue",
        "cashcashequivalentsrestrictedcashandrestrictedcashequivalents",
        "cashcashequivalentsrestrictedcashandrestrictedcashequivalentsincludingdisposalgroupanddiscontinuedoperations",
        "cash",
        "cashandduefrombanks",
        "restrictedcash",
        "restrictedcashandcashequivalents",
        "cashcashequivalentsrestrictedcashandrestrictedcashequivalentsatbeginningofperiod",
        "cashcashequivalentsrestrictedcashandrestrictedcashequivalentsatendofperiod",
    }
)


def _is_cash_balance_tag(concept: str) -> bool:
    """Fallback balance check for cash-flow ending/beginning cash lines lacking instant metadata."""
    low = _local_name(concept).lower()
    if (
        "periodincreasedecrease" in low
        or "changein" in low
        or "effectofexchangerate" in low
    ):
        return False
    return low in _CASH_BALANCE_TAGS


def _is_sign_flip_mismatch(annual: float, q1: float, q2: float, q3: float) -> bool:
    """True when Q1-Q3 all carry the opposite sign of Annual (subtracting would inflate |Q4|)."""
    if annual > 0 and q1 <= 0 and q2 <= 0 and q3 <= 0 and (q1 + q2 + q3) < 0:
        return True
    if annual < 0 and q1 >= 0 and q2 >= 0 and q3 >= 0 and (q1 + q2 + q3) > 0:
        return True
    return False


def _resolve_q_cid(
    a_concept: dict[str, Any],
    *,
    dim: bool,
    q_by_line_id: dict[str, Any],
    q_by_exact_concept: dict[str, list[dict[str, Any]]],
    a_line_ids: set[str],
    smap: Optional[dict[str, str]] = None,
) -> Any:
    """Match an annual concept to its quarterly concept_id by line_id (with exact-concept fallback for unlinked non-dim rows)."""
    lid = a_concept.get("line_id")
    if lid:
        resolved = survivor(smap or {}, str(lid))
        if resolved in q_by_line_id:
            return q_by_line_id[resolved]
    if not dim and a_concept.get("concept"):
        cands = [
            d
            for d in q_by_exact_concept.get(str(a_concept["concept"]), [])
            if not d.get("line_id")
            or survivor(smap or {}, str(d["line_id"])) not in a_line_ids
        ]
        if len(cands) == 1:
            return cands[0]["_id"]
    return None


def _local_name(concept: Any) -> str:
    return str(concept or "").split(":")[-1]


def _q4_inputs(
    a_val: float,
    a_doc_evidence: Optional[dict[str, Any]],
    fiscal_year: int,
    q_map: dict[int, float],
    q_evid: dict[int, Optional[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """The annual and Q1-Q3 inputs of a derived Q4, each with its evidence."""
    return [
        {
            "role": "annual",
            "fiscal_year": fiscal_year,
            "value": float(a_val),
            "evidence": a_doc_evidence,
        }
    ] + [
        {
            "role": f"q{q}",
            "fiscal_year": fiscal_year,
            "quarter": q,
            "value": q_map.get(q),
            "evidence": q_evid.get(q),
        }
        for q in (1, 2, 3)
    ]


@dataclass
class Q4Context:
    """What one statement's Q4 helpers read: annual rows, quarterly ids and values."""

    annual_by_local: dict[str, dict[str, Any]]
    q_cid_by_local: dict[str, Any]
    q_vals_by_cid: dict[Any, dict[int, float]]
    q_evid_by_cid: dict[Any, dict[int, Optional[dict[str, Any]]]]
    fiscal_year: int


def _q4_of(
    ctx: Q4Context, local: str, *, weighted_shares: bool = False
) -> Optional[tuple[float, dict[str, Any]]]:
    """Q4 of one line (``local`` tag name) with its derivation, or ``None`` when
    the annual or a quarter is missing."""
    a_row = ctx.annual_by_local.get(local)
    cid = ctx.q_cid_by_local.get(local)
    if a_row is None or cid is None:
        return None
    qm = ctx.q_vals_by_cid.get(cid) or {}
    if not all(q in qm for q in (1, 2, 3)):
        return None
    annual = float(a_row["value"])
    if weighted_shares:
        value = q4_weighted_shares(annual, qm[1], qm[2], qm[3])
        method = "q4_weighted_shares"
    else:
        value = q4_from_annual(annual, qm[1], qm[2], qm[3], ndigits=6)
        method = "q4_from_annual"
    if value is None:
        return None
    record = derivation(
        method,
        _q4_inputs(
            annual,
            evidence_of(a_row),
            ctx.fiscal_year,
            qm,
            ctx.q_evid_by_cid.get(cid) or {},
        ),
    )
    return (value, record) if record is not None else None


def _derived_input(role: str, found: tuple[float, dict[str, Any]]) -> dict[str, Any]:
    return {"role": role, "value": found[0], "evidence": {"derived": found[1]}}


def eps_q4(ctx: Q4Context, concept: str) -> Optional[tuple[float, dict[str, Any]]]:
    """Q4 EPS = Q4 net income / Q4 weighted shares (EPS does not subtract)."""
    spec = eps_inputs(concept)
    if spec is None:
        return None
    numerators, share_tags = spec
    net = next((r for r in (_q4_of(ctx, n) for n in numerators) if r), None)
    if net is None:
        # no net income attributable line: profit less non-controlling interest
        profit = _q4_of(ctx, "ProfitLoss")
        if profit is None:
            return None
        nci = _q4_of(ctx, "NetIncomeLossAttributableToNoncontrollingInterest")
        if nci is None:
            net = profit
        else:
            record = derivation(
                "q4_profit_less_nci",
                [_derived_input("profit_loss", profit), _derived_input("nci", nci)],
            )
            if record is None:
                return None
            net = (profit[0] - nci[0], record)
    shares = next(
        (r for r in (_q4_of(ctx, t, weighted_shares=True) for t in share_tags) if r),
        None,
    )
    if shares is None:
        return None
    eps = q4_eps(net[0], shares[0])
    if eps is None:
        return None
    record = derivation(
        "q4_eps",
        [
            _derived_input("q4_net_income", net),
            _derived_input("q4_weighted_shares", shares),
        ],
    )
    return (eps, record) if record is not None else None


def auto_calculate_q4_for_fiscal_year(
    db: Any,
    cik: str,
    fiscal_year: int,
    *,
    only_annual_concept_ids: Optional[set] = None,
    only_existing: bool = False,
    statement_types: Optional[tuple[str, ...] | list[str]] = None,
    on_existing: str = "overwrite",
    counts: Optional[Dict[str, int]] = None,
) -> Dict[str, int]:
    """Compute and upsert Q4 values for ``(cik, fiscal_year)`` when required periods exist.

    Returns a dict ``{statement_type: count_written}`` for statements where Q4
    values were computed. ``on_existing="skip"`` leaves a stored Q4 as it is
    (``--cal-q4`` without ``--upsert``); ``counts`` collects inserted / updated /
    skipped. Annual rows are matched to their quarterly rows strictly by
    ``line_id``.
    """
    tally = counts if counts is not None else {}
    if db is None or not cik or not isinstance(fiscal_year, int):
        return {}

    ac_col = db["normalized_concepts_annual"]
    av_col = db["concept_values_annual"]
    qc_col = db["normalized_concepts_quarterly"]
    qv_col = db["concept_values_quarterly"]

    now = datetime.now(timezone.utc)
    written: Dict[str, int] = {}

    target_stmts = (
        tuple(statement_types)
        if statement_types
        else ("income", "balancesheet", "cashflow")
    )
    # a line of the statement (False) and a breakdown row of it (True) follow one rule
    for stmt_type, dim in [(st, d) for st in target_stmts for d in (False, True)]:
        row_filter: Any = True if dim else {"$ne": True}
        annual_vals = list(
            av_col.find(
                {
                    "cik": cik,
                    "statement_type": stmt_type,
                    "reporting_period.fiscal_year": fiscal_year,
                    "dimension_value": row_filter,
                }
            )
        )
        if not annual_vals:
            continue

        # Map annual concept_id -> annual concept doc
        a_concept_ids = {
            v.get("concept_id") for v in annual_vals if v.get("concept_id")
        }
        a_concept_map = {
            d["_id"]: d for d in ac_col.find({"_id": {"$in": list(a_concept_ids)}})
        }
        a_by_path: dict[str, dict[str, Any]] = {}
        if dim:
            anc_paths = {
                p for d in a_concept_map.values() for p in ancestor_paths(d.get("path"))
            }
            if anc_paths:
                a_by_path = {
                    str(d["path"]): d
                    for d in ac_col.find(
                        {
                            "cik": cik,
                            "statement_type": stmt_type,
                            "path": {"$in": list(anc_paths)},
                        },
                        {"concept": 1, "path": 1, "dimension_concept": 1},
                    )
                    if d.get("path")
                }

        q_concepts = list(
            qc_col.find(
                {
                    "cik": cik,
                    "statement_type": stmt_type,
                    "dimension_concept": row_filter,
                }
            )
        )
        smap = load_survivor_map(db, cik)
        q_by_line_id: dict[str, Any] = {
            survivor(smap, str(doc["line_id"])): doc["_id"]
            for doc in q_concepts
            if bool(doc.get("dimension_concept")) == dim
            and doc.get("line_id")
            and doc.get("_id")
        }
        # Unlinked non-dimension rows (same exact concept in annual & quarterly,
        # different line_ids): allow exact concept fallback only when unique and
        # not already claimed by another annual row's line_id.
        q_by_exact_concept: dict[str, list[dict[str, Any]]] = {}
        if not dim:
            for doc in q_concepts:
                if not doc.get("dimension_concept") and doc.get("concept"):
                    q_by_exact_concept.setdefault(str(doc["concept"]), []).append(doc)
        a_line_ids = {
            survivor(smap, str(d["line_id"]))
            for d in a_concept_map.values()
            if d.get("line_id")
        }
        if not q_by_line_id and not q_by_exact_concept:
            continue

        # For income & cashflow, preload Q1, Q2, Q3 values keyed by (concept_id, quarter)
        q_vals_by_cid: dict[Any, dict[int, float]] = {}
        q_orig_by_cid: dict[Any, dict[int, float]] = {}
        # revised quarter rows per concept: their revised_info (or {})
        q_revised_by_cid: dict[Any, dict[str, Any]] = {}
        # D6 (D-134): each quarter's gate evidence, for the Q4 derivation
        q_evid_by_cid: dict[Any, dict[int, Optional[dict[str, Any]]]] = {}
        if stmt_type != "balancesheet":
            for qv in qv_col.find(
                {
                    "cik": cik,
                    "statement_type": stmt_type,
                    "reporting_period.fiscal_year": fiscal_year,
                    "reporting_period.quarter": {"$in": [1, 2, 3]},
                    "dimension_value": row_filter,
                }
            ):
                cid = qv.get("concept_id")
                q_num = (qv.get("reporting_period") or {}).get("quarter")
                val = qv.get("value")
                if cid and q_num in (1, 2, 3) and isinstance(val, (int, float)):
                    q_vals_by_cid.setdefault(cid, {})[q_num] = float(val)
                    q_evid_by_cid.setdefault(cid, {})[q_num] = evidence_of(qv)
                    as_rep = qv.get("as_reported")
                    orig_v = (
                        as_rep.get("value")
                        if isinstance(as_rep, dict)
                        and isinstance(as_rep.get("value"), (int, float))
                        else float(val)
                    )
                    q_orig_by_cid.setdefault(cid, {})[q_num] = float(orig_v)
                    if qv.get("is_revised"):
                        info = qv.get("revised_info")
                        q_revised_by_cid.setdefault(
                            cid, info if isinstance(info, dict) else {}
                        )

        loaded_quarters = {q for by_q in q_vals_by_cid.values() for q in by_q}

        annual_by_local: dict[str, dict[str, Any]] = {}
        q_cid_by_local: dict[str, Any] = {}
        for a_row in annual_vals:
            a_concept = a_concept_map.get(a_row.get("concept_id"))
            if a_concept and isinstance(a_row.get("value"), (int, float)):
                local = _local_name(a_concept.get("concept"))
                if local and local not in annual_by_local:
                    annual_by_local[local] = a_row
                    matched_q = _resolve_q_cid(
                        a_concept,
                        dim=dim,
                        q_by_line_id=q_by_line_id,
                        q_by_exact_concept=q_by_exact_concept,
                        a_line_ids=a_line_ids,
                        smap=smap,
                    )
                    if matched_q is not None:
                        q_cid_by_local[local] = matched_q

        ctx = Q4Context(
            annual_by_local, q_cid_by_local, q_vals_by_cid, q_evid_by_cid, fiscal_year
        )

        count = 0
        for av in annual_vals:
            if (
                only_annual_concept_ids is not None
                and str(av.get("concept_id")) not in only_annual_concept_ids
            ):
                continue
            a_val = av.get("value")
            if not isinstance(a_val, (int, float)):
                continue
            a_doc = a_concept_map.get(av.get("concept_id"))
            if not a_doc or a_doc.get("abstract"):
                continue

            # a breakdown row's kind of value (flow, share count) is its line item's
            if dim:
                parent_doc = owner_row_of(a_doc, a_by_path)
                c_name = str(
                    (parent_doc or {}).get("concept") or a_doc.get("concept_name") or ""
                )
            else:
                c_name = str(a_doc.get("concept") or "")
            q_cid = _resolve_q_cid(
                a_doc,
                dim=dim,
                q_by_line_id=q_by_line_id,
                q_by_exact_concept=q_by_exact_concept,
                a_line_ids=a_line_ids,
                smap=smap,
            )
            if not q_cid:
                continue
            if dim and classify(c_name) is ConceptKind.EPS:
                continue  # a per-share figure is found from net income and shares

            av_as_rep = av.get("as_reported")
            a_orig_val = (
                float(av_as_rep["value"])
                if isinstance(av_as_rep, dict)
                and isinstance(av_as_rep.get("value"), (int, float))
                else float(a_val)
            )
            any_input_revised = bool(av.get("is_revised")) or (
                q_cid in q_revised_by_cid
            )

            eps_derived: Optional[dict[str, Any]] = None
            kind = ConceptKind.FLOW
            balance = False
            if stmt_type == "balancesheet":
                q4_val = float(a_val)
                q4_orig_val = a_orig_val
            else:
                q_map = q_vals_by_cid.get(q_cid) or {}
                balance = stmt_type == "cashflow" and (
                    is_balance(evidence_of(av)) or _is_cash_balance_tag(c_name)
                )
                if stmt_type == "cashflow" and not balance and loaded_quarters:
                    q_map = q_vals_by_cid.setdefault(q_cid, {})
                    # a quarter that is stored but lacks this line had none
                    for q in loaded_quarters - set(q_map):
                        q_map[q] = 0.0
                        q_evid_by_cid.setdefault(q_cid, {})[q] = dict(NOT_REPORTED)
                kind = classify(c_name)
                if kind is ConceptKind.RATE:
                    continue  # percentages/margins are not additive across quarters
                # an EPS is found from Q4 net income and shares, so it needs no EPS quarters
                if (
                    not balance
                    and kind is not ConceptKind.EPS
                    and not all(q in q_map for q in (1, 2, 3))
                ):
                    continue
                q_orig = q_orig_by_cid.get(q_cid) or q_map
                if balance or kind is ConceptKind.SHARES_ON_DATE:
                    q4_val = float(a_val)
                    q4_orig_val = a_orig_val
                elif kind is ConceptKind.EPS:
                    eps_found = eps_q4(ctx, c_name)
                    if eps_found is None:
                        continue
                    q4_val, eps_derived = eps_found
                    q4_orig_val = q4_val
                elif kind is ConceptKind.WEIGHTED_SHARES:
                    shares_val = q4_weighted_shares(
                        float(a_val), q_map[1], q_map[2], q_map[3]
                    )
                    if shares_val is None:
                        continue
                    q4_val = shares_val
                    q4_orig_val = (
                        q4_weighted_shares(
                            a_orig_val,
                            q_orig.get(1, q_map[1]),
                            q_orig.get(2, q_map[2]),
                            q_orig.get(3, q_map[3]),
                        )
                        or q4_val
                    )
                else:
                    if _is_sign_flip_mismatch(
                        float(a_val), q_map[1], q_map[2], q_map[3]
                    ):
                        continue
                    q4_val = q4_from_annual(
                        float(a_val), q_map[1], q_map[2], q_map[3], ndigits=6
                    )
                    q4_orig_val = q4_from_annual(
                        a_orig_val,
                        q_orig.get(1, q_map[1]),
                        q_orig.get(2, q_map[2]),
                        q_orig.get(3, q_map[3]),
                        ndigits=6,
                    )

            q4_is_revised = any_input_revised and abs(q4_val - q4_orig_val) > max(
                abs(q4_val) * 1e-6, 1.0
            )
            orig_acc = (
                av_as_rep.get("accession_number")
                if isinstance(av_as_rep, dict)
                else None
            ) or av.get("accession_number")
            orig_fd = (
                av_as_rep.get("filing_date") if isinstance(av_as_rep, dict) else None
            ) or av.get("filing_date")
            orig_form = (
                (av_as_rep.get("form_type") if isinstance(av_as_rep, dict) else None)
                or av.get("form_type")
                or "10-K"
            )
            q4_as_reported: dict[str, Any] = {
                "value": q4_orig_val,
                "accession_number": orig_acc,
                "form_type": orig_form,
                "source": "auto_q4_from_annual",
            }
            if orig_fd:
                q4_as_reported["filing_date"] = orig_fd

            av_revised = (
                av.get("revised_info")
                if isinstance(av.get("revised_info"), dict)
                else None
            )
            q4_revised_info = None
            if q4_is_revised:
                if stmt_type == "balancesheet" and av_revised:
                    q4_revised_info = dict(av_revised)
                    if not q4_revised_info.get("revised_filing_date") and av.get(
                        "filing_date"
                    ):
                        q4_revised_info["revised_filing_date"] = av.get("filing_date")
                else:
                    delta = round(q4_val - q4_orig_val, 6)
                    q4_revised_info = {
                        "previous_value": q4_orig_val,
                        "delta": delta,
                        "delta_pct": round(delta / abs(q4_orig_val), 6)
                        if q4_orig_val != 0
                        else None,
                        "revised_by_accession": (av_revised or {}).get(
                            "revised_by_accession"
                        )
                        or av.get("accession_number"),
                        "revised_by_form": (av_revised or {}).get("revised_by_form")
                        or av.get("form_type")
                        or "10-K",
                        "revision_source": "derived_from_revised",
                        **_reason_of_inputs(
                            av_revised if av.get("is_revised") else None,
                            q_revised_by_cid.get(q_cid),
                        ),
                    }
                    revised_fd = (av_revised or {}).get(
                        "revised_filing_date"
                    ) or av.get("filing_date")
                    if revised_fd:
                        q4_revised_info["revised_filing_date"] = revised_fd

            q4_revisions: list[dict[str, Any]] | None = None
            if (
                stmt_type == "balancesheet"
                and isinstance(av.get("revisions"), list)
                and av["revisions"]
            ):
                q4_revisions = [dict(r) for r in av["revisions"] if isinstance(r, dict)]
            else:
                base_rev: dict[str, Any] = {
                    "value": q4_orig_val,
                    "accession_number": orig_acc,
                    "form_type": orig_form,
                    "role": "original_primary",
                    "source": "auto_q4_from_annual",
                }
                if orig_fd:
                    base_rev["filing_date"] = orig_fd
                q4_revisions = [base_rev]
                if q4_is_revised:
                    rev2: dict[str, Any] = {
                        "value": q4_val,
                        "accession_number": (q4_revised_info or {}).get(
                            "revised_by_accession"
                        )
                        or av.get("accession_number"),
                        "form_type": (q4_revised_info or {}).get("revised_by_form")
                        or av.get("form_type")
                        or "10-K",
                        "role": (
                            "amendment"
                            if (q4_revised_info or {}).get("revision_source")
                            == "amendment"
                            else "comparative_revision"
                        ),
                        "source": "auto_q4_from_annual",
                    }
                    if (q4_revised_info or {}).get("revised_filing_date"):
                        rev2["filing_date"] = q4_revised_info["revised_filing_date"]
                    q4_revisions.append(rev2)

            a_rp = av.get("reporting_period") or {}
            # Q4 goes by the name and unit of the annual figure it comes from (D-237)
            q4_named = {
                name: av[name]
                for name in ("reported_concept", "reported_label", "unit", "currency")
                if av.get(name)
            }
            q4_rp = {
                "end_date": a_rp.get("end_date"),
                "period_date": a_rp.get("period_date"),
                "fiscal_year": fiscal_year,
                "quarter": 4,
            }

            existing = qv_col.find_one(
                {
                    "cik": cik,
                    "concept_id": q_cid,
                    "reporting_period.fiscal_year": fiscal_year,
                    "reporting_period.quarter": 4,
                    "dimension_value": row_filter,
                }
            )
            av_sign = (
                av.get("sec_html_sign")
                if isinstance(av.get("sec_html_sign"), dict)
                else None
            )
            # D6 (D-134): a balance-sheet Q4 is the annual cell itself; any
            # other Q4 is derived and written only when every input passed
            # the SEC gate, with a ``derived`` record of those inputs.
            derived: Optional[dict[str, Any]] = None
            a_input = {
                "role": "annual",
                "fiscal_year": fiscal_year,
                "value": float(a_val),
                "evidence": evidence_of(av),
            }
            if stmt_type == "balancesheet":
                pass  # copied as it is: nothing is computed
            elif balance:
                derived = derivation("annual_balance", [a_input])
            elif kind is ConceptKind.SHARES_ON_DATE:
                derived = derivation("annual_share_count", [a_input])
            elif kind is ConceptKind.EPS:
                derived = eps_derived
            else:
                derived = derivation(
                    "q4_weighted_shares"
                    if kind is ConceptKind.WEIGHTED_SHARES
                    else "q4_from_annual",
                    _q4_inputs(
                        float(a_val),
                        evidence_of(av),
                        fiscal_year,
                        q_vals_by_cid.get(q_cid) or {},
                        q_evid_by_cid.get(q_cid) or {},
                    ),
                )
            evidence_fields: dict[str, Any] = (
                {"sec_html_sign": av_sign}
                if derived is None
                else {"derived": derived, "sec_html_sign": None}
            )
            if existing and on_existing == "skip":
                tally["skipped"] = tally.get("skipped", 0) + 1
                continue
            if existing:
                tally["updated"] = tally.get("updated", 0) + 1
                existing_as_rep = existing.get("as_reported")
                if (
                    isinstance(existing_as_rep, dict)
                    and orig_fd
                    and not existing_as_rep.get("filing_date")
                ):
                    existing_as_rep = {**existing_as_rep, "filing_date": orig_fd}
                set_doc: dict[str, Any] = {
                    "value": q4_val,
                    "reporting_period": q4_rp,
                    "calculated": bool(av.get("calculated", False)),
                    "source": "auto_q4_from_annual",
                    "form_type": av.get("form_type") or "10-K",
                    "accession_number": av.get("accession_number"),
                    "as_reported": existing_as_rep or q4_as_reported,
                    "is_revised": q4_is_revised,
                    "revisions": q4_revisions,
                    **q4_named,
                    **evidence_fields,
                }
                if av.get("filing_date"):
                    set_doc["filing_date"] = av.get("filing_date")
                if q4_revised_info:
                    set_doc["revised_info"] = q4_revised_info
                qv_col.update_one({"_id": existing["_id"]}, {"$set": set_doc})
            elif not only_existing:
                ins_doc: dict[str, Any] = {
                    "concept_id": q_cid,
                    "cik": cik,
                    "statement_type": stmt_type,
                    "form_type": av.get("form_type") or "10-K",
                    "reporting_period": q4_rp,
                    "value": q4_val,
                    "created_at": now,
                    "dimension_value": dim,
                    "calculated": bool(av.get("calculated", False)),
                    "source": "auto_q4_from_annual",
                    "accession_number": av.get("accession_number"),
                    "as_reported": q4_as_reported,
                    "is_revised": q4_is_revised,
                    "revisions": q4_revisions,
                    **q4_named,
                    **evidence_fields,
                }
                if av.get("filing_date"):
                    ins_doc["filing_date"] = av.get("filing_date")
                if q4_revised_info:
                    ins_doc["revised_info"] = q4_revised_info
                qv_col.insert_one(ins_doc)
                tally["inserted"] = tally.get("inserted", 0) + 1
            else:
                continue
            count += 1

        if count > 0:
            written[stmt_type] = written.get(stmt_type, 0) + count
            if stmt_type == "cashflow" and not dim:
                add_cash_flow_lines(qv_col, qc_col, cik, fiscal_year, 4)

    return written


Q4_MODES = ("default", "upsert", "replace")


def calculate_q4_for_company(
    db: Any,
    cik: str,
    *,
    mode: str = "default",
    fiscal_years: Optional[list[int]] = None,
    statement_types: Optional[list[str]] = None,
) -> Dict[str, Any]:
    """``--cal-q4``: calculate Q4 from the stored annual and Q1-Q3 values (D-207).

    Same rules as a stock load: ``default`` keeps a stored Q4 and fills only the
    missing ones, ``upsert`` recalculates and updates stored Q4 values, ``replace``
    deletes the Q4 values in scope first. Q4 values that came from an 8-K/6-K
    earnings release are never deleted here. Nothing is downloaded.
    """

    if mode not in Q4_MODES:
        raise ValueError(f"unknown Q4 mode {mode!r}")
    stmts = list(statement_types or ("income", "balancesheet", "cashflow"))
    stored = {
        fy
        for fy in db["concept_values_annual"].distinct(
            "reporting_period.fiscal_year",
            {"cik": cik, "statement_type": {"$in": stmts}},
        )
        if isinstance(fy, int)
    }
    # the requested years that have an annual value; all of them when none asked
    years = sorted(stored & set(fiscal_years) if fiscal_years else stored)
    tally: Dict[str, int] = {"inserted": 0, "updated": 0, "skipped": 0, "deleted": 0}
    no_inputs: list[int] = []
    for fy in years:
        if mode == "replace":
            tally["deleted"] += (
                db["concept_values_quarterly"]
                .delete_many(
                    {
                        "cik": cik,
                        "statement_type": {"$in": stmts},
                        "reporting_period.fiscal_year": fy,
                        "reporting_period.quarter": 4,
                        "$or": [
                            {"earning_data": {"$ne": True}},
                            {
                                "earning_data": True,
                                "form_type": {"$nin": list(_EARNINGS_FORMS)},
                                "$or": [
                                    {"source": "auto_q4_from_annual"},
                                    {
                                        "reporting_period.note": {
                                            "$in": list(_LEGACY_CALC_Q4_NOTES)
                                        }
                                    },
                                ],
                            },
                        ],
                    }
                )
                .deleted_count
            )
        q4_scope = {
            "cik": cik,
            "statement_type": {"$in": stmts},
            "reporting_period.fiscal_year": fy,
            "reporting_period.quarter": 4,
        }
        rows_before = db["concept_values_quarterly"].count_documents(q4_scope)
        inserted_before = tally["inserted"]
        before = sum(tally.values())
        try:
            auto_calculate_q4_for_fiscal_year(
                db,
                cik,
                fy,
                statement_types=stmts,
                on_existing="skip" if mode == "default" else "overwrite",
                counts=tally,
            )
        finally:
            # rows written by helper steps (cash flow lines) count as inserted too
            added = (
                db["concept_values_quarterly"].count_documents(q4_scope) - rows_before
            )
            tally["inserted"] = inserted_before + max(added, 0)
        if sum(tally.values()) == before:
            no_inputs.append(fy)
    return {**tally, "fiscal_years": years, "no_inputs": no_inputs}
