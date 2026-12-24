"""Automatic Q4 calculation from Annual (10-K / 20-F) and Q1–Q3 data.

Whenever an annual filing is persisted (or when Q1–Q3 finish persisting for a
fiscal year whose annual data is already stored), this module computes Q4 values
into ``concept_values_quarterly``:
  - Balance Sheet: point-in-time at fiscal year end (Q4 = Annual).
  - Income & Cash Flow: Q4 = Annual - (Q1 + Q2 + Q3) for every concept where
    Annual, Q1, Q2, and Q3 are all present (with share counts kept as Annual).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

from gotham.application.xbrl_ingest.cash_flow_lines import (
    BEGINNING_BALANCE,
    add_cash_flow_lines,
)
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
from gotham.domain.concepts.labels import (
    CATCH_ALL_LABELS,
    clean_label,
    line_label_key,
)
from gotham.domain.statements.derivation import (
    NOT_REPORTED,
    derivation,
    evidence_of,
    is_balance,
    replaced_before,
)
from gotham.domain.statements.quarter_rows import (
    AnnualLine,
    Pairing,
    QuarterRow,
    group_changed,
    pair_quarters,
)
from gotham.domain.statements.stock_splits import Split, load_splits, ratios_since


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
    """True when the year is stored with the other sign than its quarters (subtracting
    would inflate |Q4|).

    A line that only has the wrong sign is over the year at least as large as in its
    largest quarter. A smaller year of the other sign is a real turn in the fourth
    quarter, such as a tax benefit after three quarters of expense (D-263).
    """
    quarters = (q1, q2, q3)
    if not any(quarters) or not annual:
        return False
    opposite = all(q * annual <= 0 for q in quarters)
    return opposite and abs(annual) >= max(abs(q) for q in quarters)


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


def _label_of(row: dict[str, Any], value: Optional[dict[str, Any]] = None) -> str:
    text = (value or {}).get("reported_label") or row.get("label")
    key = line_label_key(clean_label(text))
    return "" if key in CATCH_ALL_LABELS else key


def _first_reported(av: dict[str, Any]) -> dict[str, Any]:
    """An annual figure as its own filing gave it, to be less quarters on that basis."""
    first = av.get("as_reported")
    if not isinstance(first, dict) or not isinstance(first.get("value"), (int, float)):
        return av
    names = ("value", "accession_number", "form_type", "filing_date")
    return {
        **av,
        **{n: first[n] for n in names if first.get(n) is not None},
        "is_revised": False,
        "revised_info": None,
        "merged_away": None,
    }


def _merging_filing(value: dict[str, Any]) -> Any:
    return (value.get("merged_away") or {}).get("accession_number")


def _on_quarters_basis(
    annual_vals: list[dict[str, Any]],
    moved: set[Any],
    restated: set[Any],
    balances: set[Any],
    with_quarters: set[Any],
    proven: frozenset[Any] = frozenset(),
    sections: Optional[Mapping[Any, str]] = None,
) -> list[dict[str, Any]]:
    """The year on the lines its quarters stand on.

    A filing that merged lines of an earlier year moved figures between them for the
    whole year. While the quarters keep the old lines Q4 keeps them too (D-255). When
    later 10-Qs merged the quarters as well (*moved*: annual rows whose quarters were
    emptied), those lines and the ones *restated* with them take the new year (D-269).
    A balance on a date (*balances*) has no quarters to agree with: its Q4 is the figure
    at the end of the year as last reported (D-282), and none when it was split into
    others (D-303). A line that the merging filing gave
    first, whose amount is in the quarters under the old lines, is left out: the old lines
    have it in their Q4 (D-299). *with_quarters* are the rows the quarters have. Had the
    quarters moved to it, it would be one of those (D-305). The
    rows *proven* by their section take the year as it is now (D-302). What the quarters
    of one section did says nothing of the lines of another one: *sections* is where each
    row stands, and a total of the statement follows every section (D-343).
    """
    merged_by = {_merging_filing(v) for v in annual_vals} - {None}
    if not merged_by:
        return annual_vals
    where = sections or {}
    both = {
        (_merging_filing(v), where.get(v.get("concept_id")))
        for v in annual_vals
        if v.get("concept_id") in moved
    }

    def moved_too(v: dict[str, Any], by: Any) -> bool:
        section = where.get(v.get("concept_id"))
        return any(by == filing and section in (None, s) for filing, s in both)

    def basis(v: dict[str, Any]) -> dict[str, Any]:
        if v.get("concept_id") in balances or v.get("concept_id") in proven:
            return v
        if v.get("merged_away"):
            return v if v.get("concept_id") in moved else _first_reported(v)
        by = (v.get("revised_info") or {}).get("revised_by_accession")
        if by not in merged_by or (
            v.get("concept_id") in restated and moved_too(v, by)
        ):
            return v
        return _first_reported(v)

    def is_new(v: dict[str, Any]) -> bool:
        first = v.get("as_reported") or v
        return (
            not v.get("merged_away")
            and v.get("concept_id") not in with_quarters | balances | proven
            and first.get("accession_number") in merged_by
        )

    return [basis(v) for v in annual_vals if not is_new(v)]


def _breakdown_of(row: dict[str, Any]) -> Optional[tuple[str, str]]:
    """The line and the axis a breakdown row splits; None for a row on two axes."""
    axis, _, member = str(row.get("dimension_signature") or "").partition("=")
    if not axis or not member or "|" in member:
        return None
    return str(row.get("concept_name") or ""), axis


def _redefined_breakdowns(
    annual_vals: list[dict[str, Any]],
    rows: dict[Any, dict[str, Any]],
    linked: dict[Any, Any],
    quarters: dict[Any, dict[int, float]],
) -> set[Any]:
    """Annual breakdown rows whose members mean something else than in the quarters."""
    groups: dict[tuple[str, str], dict[Any, float]] = {}
    for av in annual_vals:
        row = rows.get(av.get("concept_id"))
        key = _breakdown_of(row) if row else None
        # only sales never shrink: the profit of a segment may turn to a loss
        if key and not re.search(r"revenue|sales", key[0], re.IGNORECASE):
            continue
        if key and isinstance(av.get("value"), (int, float)):
            groups.setdefault(key, {})[av["concept_id"]] = float(av["value"])
    changed: set[Any] = set()
    for members in groups.values():
        held = {a: quarters.get(linked.get(a)) or {} for a in members}
        if group_changed(members, held):
            changed |= set(members)
    return changed


def _by_annual_row(
    pairs: dict[Any, Pairing], by_row: dict[Any, dict[int, Any]]
) -> dict[Any, dict[int, Any]]:
    """Figures by annual row: each quarter from the quarterly row that holds it."""
    return {
        a_id: {
            q: by_row[row][q]
            for q, row in pair.sources.items()
            if q in (by_row.get(row) or {})
        }
        for a_id, pair in pairs.items()
    }


def _drop_stale_q4(qv_col: Any, cik: str, fiscal_year: int, row_ids: list[Any]) -> None:
    """Remove the Q4 an earlier calculation wrote to a row the year does not belong to."""
    if row_ids:
        qv_col.delete_many(
            {
                "cik": cik,
                "concept_id": {"$in": row_ids},
                "reporting_period.fiscal_year": fiscal_year,
                "reporting_period.quarter": 4,
                "source": "auto_q4_from_annual",
            }
        )


def _empty_year_end(
    qv_col: Any, cik: str, fiscal_year: int, row_id: Any, av: dict[str, Any]
) -> None:
    """The year-end balance of a line that was merged away is empty in Q4 too."""
    qv_col.update_one(
        {
            "cik": cik,
            "concept_id": row_id,
            "reporting_period.fiscal_year": fiscal_year,
            "reporting_period.quarter": 4,
        },
        {
            "$set": {
                name: av.get(name)
                for name in ("value", "as_reported", "is_revised", "revised_info")
            }
            | {"merged_away": av["merged_away"]},
        },
    )


def _local_name(concept: Any) -> str:
    return str(concept or "").split(":")[-1]


def _replaced(quarters: Optional[Mapping[int, Any]]) -> float:
    """What the year has of lines this one replaced in the middle of it (D-327)."""
    return sum(replaced_before(evidence) for evidence in (quarters or {}).values())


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
    #: ratios of the stock splits since the year began (D-344)
    splits: tuple[float, ...] = ()


def _year_splits(
    splits: tuple[Split, ...], annual_vals: list[dict]
) -> tuple[float, ...]:
    ends = ((v.get("reporting_period") or {}).get("end_date") for v in annual_vals)
    end = next((e for e in ends if isinstance(e, datetime)), None)
    return ratios_since(splits, end)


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
        value = q4_weighted_shares(annual, qm[1], qm[2], qm[3], splits=ctx.splits)
        method = "q4_weighted_shares"
    else:
        replaced = _replaced(ctx.q_evid_by_cid.get(cid))
        value = q4_from_annual(annual - replaced, qm[1], qm[2], qm[3], ndigits=6)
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
    proven_in_q4: frozenset[Any] = frozenset(),
    as_first_filed: frozenset[Any] = frozenset(),
) -> Dict[str, int]:
    """Compute and upsert Q4 values for ``(cik, fiscal_year)`` when required periods exist.

    Returns a dict ``{statement_type: count_written}`` for statements where Q4
    values were computed. ``on_existing="skip"`` leaves a stored Q4 as it is
    (``--cal-q4`` without ``--upsert``); ``counts`` collects inserted / updated /
    skipped. Annual rows are matched to their quarterly rows strictly by
    ``line_id``. ``proven_in_q4``: annual rows whose section total proves that the year
    has another sign than its quarters because of its fourth quarter (D-300).
    ``as_first_filed``: annual rows whose Q4 is right only with the figures the filings of
    the year gave (D-339).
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
    company_splits = load_splits(db, cik)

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
        q_tags_by_cid: dict[Any, dict[int, str]] = {}
        q_labels_by_cid: dict[Any, dict[int, str]] = {}
        merged_rows: set[Any] = set()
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
                if qv.get("merged_away"):
                    merged_rows.add(cid)
                if cid and q_num in (1, 2, 3) and isinstance(val, (int, float)):
                    q_vals_by_cid.setdefault(cid, {})[q_num] = float(val)
                    q_evid_by_cid.setdefault(cid, {})[q_num] = evidence_of(qv)
                    q_tags_by_cid.setdefault(cid, {})[q_num] = str(
                        qv.get("reported_concept") or ""
                    )
                    q_labels_by_cid.setdefault(cid, {})[q_num] = _label_of(
                        {}, {"reported_label": qv.get("reported_label")}
                    )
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

        linked_rows = {
            a_id: _resolve_q_cid(
                a_row,
                dim=dim,
                q_by_line_id=q_by_line_id,
                q_by_exact_concept=q_by_exact_concept,
                a_line_ids=a_line_ids,
                smap=smap,
            )
            for a_id, a_row in a_concept_map.items()
        }
        if stmt_type != "balancesheet":
            moved = {a for a, row in linked_rows.items() if row in merged_rows}
            all_rows = {v.get("concept_id") for v in annual_vals}
            annual_vals = _on_quarters_basis(
                annual_vals,
                moved,
                {a for a, row in linked_rows.items() if row in q_revised_by_cid},
                {
                    v["concept_id"]
                    for v in annual_vals
                    if v.get("concept_id") in a_concept_map
                    and stmt_type == "cashflow"
                    and (
                        is_balance(evidence_of(v))
                        or _is_cash_balance_tag(
                            str(a_concept_map[v["concept_id"]].get("concept") or "")
                        )
                    )
                },
                {a for a, row in linked_rows.items() if q_vals_by_cid.get(row)},
                proven_in_q4,
                {
                    a: path.split(".")[0]
                    for a, row in a_concept_map.items()
                    if "." in (path := str(row.get("path") or ""))
                },
            )
            if on_existing != "skip":
                # a line that still has its amount in Q4 is given as first reported
                gone = {
                    v["concept_id"] for v in annual_vals if v.get("merged_away")
                } | (all_rows - {v.get("concept_id") for v in annual_vals})
                _drop_stale_q4(
                    qv_col,
                    cik,
                    fiscal_year,
                    [
                        linked_rows[a]
                        for a in gone
                        if linked_rows.get(a) is not None
                        and (
                            only_annual_concept_ids is None
                            or str(a) in only_annual_concept_ids
                        )
                    ],
                )
        figures = {
            v["concept_id"]: v
            for v in annual_vals
            if v.get("concept_id") in a_concept_map
            and isinstance(v.get("value"), (int, float))
        }
        redefined: set[Any] = set()
        if stmt_type == "balancesheet" or dim:
            pairs = {
                a_id: Pairing(row, dict.fromkeys(q_vals_by_cid.get(row) or {}, row))
                for a_id, row in linked_rows.items()
                if row is not None
            }
            if dim and stmt_type != "balancesheet":
                redefined = _redefined_breakdowns(
                    annual_vals, a_concept_map, linked_rows, q_vals_by_cid
                )
        else:
            pairs = pair_quarters(
                {
                    a_id: AnnualLine(
                        str(av.get("reported_concept") or ""),
                        linked_rows[a_id],
                        _label_of(a_concept_map[a_id], av),
                    )
                    for a_id, av in figures.items()
                    if not a_concept_map[a_id].get("abstract")
                },
                {
                    doc["_id"]: QuarterRow(
                        q_tags_by_cid.get(doc["_id"]) or {},
                        _label_of(doc),
                        q_labels_by_cid.get(doc["_id"]) or {},
                    )
                    for doc in q_concepts
                    if doc.get("_id") and not doc.get("abstract")
                },
            )
            if on_existing != "skip" and only_annual_concept_ids is None:
                written_to = {p.row for p in pairs.values()}
                _drop_stale_q4(
                    qv_col,
                    cik,
                    fiscal_year,
                    [
                        row
                        for a_id, row in linked_rows.items()
                        if a_id in figures and row is not None and row not in written_to
                    ]
                    # quarters that were all emptied as merged since (D-332)
                    + list(merged_rows - set(q_vals_by_cid) - written_to),
                )

        # from here on the quarters are kept by the annual row they belong to
        row_revisions = q_revised_by_cid
        q_vals_by_cid = _by_annual_row(pairs, q_vals_by_cid)
        q_orig_by_cid = _by_annual_row(pairs, q_orig_by_cid)
        q_evid_by_cid = _by_annual_row(pairs, q_evid_by_cid)
        q_revised_by_cid = {
            a_id: row_revisions[row]
            for a_id, pair in pairs.items()
            for row in dict.fromkeys(pair.sources.values())
            if row in row_revisions
        }

        annual_by_local: dict[str, dict[str, Any]] = {}
        q_cid_by_local: dict[str, Any] = {}
        for a_row in annual_vals:
            a_concept = a_concept_map.get(a_row.get("concept_id"))
            if a_concept and isinstance(a_row.get("value"), (int, float)):
                local = _local_name(a_concept.get("concept"))
                if local and local not in annual_by_local:
                    annual_by_local[local] = a_row
                    if a_row["concept_id"] in pairs:
                        q_cid_by_local[local] = a_row["concept_id"]

        ctx = Q4Context(
            annual_by_local,
            q_cid_by_local,
            q_vals_by_cid,
            q_evid_by_cid,
            fiscal_year,
            _year_splits(company_splits, annual_vals),
        )

        count = 0
        for av in annual_vals:
            if (
                only_annual_concept_ids is not None
                and str(av.get("concept_id")) not in only_annual_concept_ids
            ):
                continue
            pair = pairs.get(av.get("concept_id"))
            if av.get("concept_id") in redefined:
                av = _first_reported(av)
            a_val = av.get("value")
            if av.get("merged_away") and stmt_type == "balancesheet" and pair:
                _empty_year_end(qv_col, cik, fiscal_year, pair.row, av)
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
            if pair is None or c_name == BEGINNING_BALANCE:
                continue  # the opening balance is found from the closing one (D-282)
            q_cid, a_id = pair.row, av["concept_id"]
            if dim and classify(c_name) is ConceptKind.EPS:
                continue  # a per-share figure is found from net income and shares

            av_as_rep = av.get("as_reported")
            a_orig_val = (
                float(av_as_rep["value"])
                if isinstance(av_as_rep, dict)
                and isinstance(av_as_rep.get("value"), (int, float))
                else float(a_val)
            )
            any_input_revised = bool(av.get("is_revised")) or (a_id in q_revised_by_cid)

            eps_derived: Optional[dict[str, Any]] = None
            kind = ConceptKind.FLOW
            balance = False
            if stmt_type == "balancesheet":
                q4_val = float(a_val)
                q4_orig_val = a_orig_val
            else:
                q_map = q_vals_by_cid.get(a_id) or {}
                if a_id in as_first_filed:
                    q_map = {**q_map, **(q_orig_by_cid.get(a_id) or {})}
                    q_vals_by_cid[a_id] = q_map  # the inputs that are stored
                    a_val, any_input_revised = a_orig_val, False
                balance = stmt_type == "cashflow" and (
                    is_balance(evidence_of(av)) or _is_cash_balance_tag(c_name)
                )
                if (
                    (stmt_type == "cashflow" or a_id in proven_in_q4)
                    and not balance
                    and loaded_quarters
                ):
                    q_map = q_vals_by_cid.setdefault(a_id, {})
                    # a quarter that is stored but lacks this line had none
                    for q in loaded_quarters - set(q_map):
                        q_map[q] = 0.0
                        q_evid_by_cid.setdefault(a_id, {})[q] = dict(NOT_REPORTED)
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
                q_orig = q_orig_by_cid.get(a_id) or q_map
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
                        float(a_val), q_map[1], q_map[2], q_map[3], splits=ctx.splits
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
                            splits=ctx.splits,
                        )
                        or q4_val
                    )
                else:
                    if a_id not in (
                        proven_in_q4 | as_first_filed
                    ) and _is_sign_flip_mismatch(
                        float(a_val), q_map[1], q_map[2], q_map[3]
                    ):
                        continue
                    if a_id in redefined and float(a_val) < sum(
                        q_map[q] for q in (1, 2, 3)
                    ):
                        continue  # no figure of the year in the quarters' terms
                    replaced = _replaced(q_evid_by_cid.get(a_id))
                    q4_val = q4_from_annual(
                        float(a_val) - replaced, q_map[1], q_map[2], q_map[3], ndigits=6
                    )
                    q4_orig_val = q4_from_annual(
                        a_orig_val - replaced,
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
                            q_revised_by_cid.get(a_id),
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
                        q_vals_by_cid.get(a_id) or {},
                        q_evid_by_cid.get(a_id) or {},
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
