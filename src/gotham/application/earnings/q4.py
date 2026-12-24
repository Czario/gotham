"""Q4 derivation for annual filings — income statement only.

After an ANNUAL filing is saved to ``concept_values_annual`` (Q4 == annual in
this pipeline, so the quarterly collection has no Q4 for that fiscal year),
derive Q4 quarterly values from the saved annual values:

    Q4 = Annual − (Q1 + Q2 + Q3)

This is a faithful port of the ``calculations`` project's
``services/q4_calculation_service.py`` + ``repositories/financial_repository.py``
(``--calculate-q4 --statement is`` scope: income statement only), adapted to
this pipeline's schema and invariants:

  • **Flow concepts** (revenue, expenses): Q4 = Annual − (Q1 + Q2 + Q3).
    In strict mode (default) a missing Q1/Q2/Q3 or annual value SKIPS the
    concept — a fabricated Q4 must never be stored.  With
    ``Q4_ALLOW_INCOMPLETE=1`` missing values are treated as 0 (the source
    project's behavior).
  • **Point-in-time concepts** (cash balances, shares outstanding on a date,
    period markers): Q4 = Annual (copied verbatim, never differenced).
  • **Weighted-average shares**: Q4 = 4 x Annual − (Q1 + Q2 + Q3), and
    **EPS**: Q4 = Q4 net income / Q4 weighted shares (D-184). Both are the
    rules of the 10-K load and are skipped when an input is missing.
  • **Concept matching** (annual → quarterly): same concept name with path
    proximity scoring for duplicate names; label + path / label + path-prefix
    for dimensional/segment rows whose names differ between collections
    (e.g. quarterly ``aapl:AmericasSegmentMember`` vs annual
    ``us-gaap:OperatingSegmentsMember``); XBRL dimension-member identity as
    the final fallback.
  • **Idempotent**: an existing Q4 for (concept_id, fiscal_year) is skipped
    unless the annual save REPLACED an existing period (``recalculate``), in
    which case the Q4 is upserted — write-first, never delete-before-write.
  • **Never fails a run**: every concept is processed independently; failures
    land in the returned summary (observability), never in the run status.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from bson import ObjectId

from gotham.domain.earnings.currency import is_currency_code
from gotham.domain.earnings.deaccumulate import q4_from_annual
from gotham.application.earnings.deaccumulate import (
    is_beginning_cash_concept,
    is_ending_cash_concept,
)
from gotham.domain.earnings.period import DetectedPeriod
from gotham.application.earnings.runtime import database
from gotham.application.xbrl_ingest.q4 import Q4Context, eps_q4
from gotham.domain.concepts.labels import split_member_label as _clean_label
from gotham.domain.concepts.row_identity import ancestor_paths, owner_row_of
from gotham.domain.concepts.line_survivors import (
    absorbed_ids,
    load_survivor_map,
    survivor,
)
from gotham.domain.statements.concept_kind import (
    ConceptKind,
    classify,
    eps_inputs,
    q4_weighted_shares,
)
from gotham.domain.statements.derivation import evidence_of
from gotham.domain.statements.stock_splits import load_splits, ratios_since

logger = logging.getLogger(__name__)


def _database() -> Any:
    """The normalize database, from the earnings runtime (D-140)."""
    return database()


# Point-in-time concept patterns — ported verbatim from the calculations
# project (services/q4_calculation_service.py).  These concepts are snapshots
# at a specific date (ending balances, shares on a date, period markers) rather than flows over a period, so the Q4 = Annual − (Q1+Q2+Q3)
# differencing does NOT apply: Q4 = Annual (copied).
_POINT_IN_TIME_PATTERNS = [
    # Cash and equivalents (balance sheet items - ending balances)
    "CashAndCashEquivalents",
    "CashCashEquivalents",
    "RestrictedCash",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    # Period markers
    "EndOfYear",
    "EndOfPeriod",
    "EndOfTheYear",
    "EndOfThePeriod",
    "BeginningOfYear",
    "BeginningOfPeriod",
    "BeginningOfTheYear",
    "BeginningOfThePeriod",
    "AtEndOf",
    "AtBeginningOf",
    # Shares outstanding on a date (weighted averages have their own rule, D-184)
    "SharesOutstanding",
    "CommonStockSharesOutstanding",
    "StockSharesOutstanding",
    # Exchange rate effects and increases/decreases (these are reconciliation items)
    "PeriodIncreaseDecrease",
    "EffectOfExchangeRate",
    "EffectOfExchange",
    # Ending/beginning balances
    "EndingBalance",
    "BeginningBalance",
    "ClosingBalance",
    "OpeningBalance",
]


def _is_point_in_time_concept(
    concept_name: str,
    label: str = "",
    statement_type: str = "income",
) -> bool:
    """True when *concept_name*/*label* matches a point-in-time pattern or statement type.

    - All Balance Sheet items are point-in-time snapshots as of the period end date
      (Assets, Liabilities, Equity ending balances). Therefore Q4 = Annual.
    - Cash Flow ending/beginning balances and period markers are point-in-time.
    - Shares outstanding on a date are point-in-time; weighted averages are not.
    - Other Income Statement and Cash Flow operating/investing/financing metrics are flows.
    """
    if statement_type == "balancesheet":
        return True
    if classify(concept_name) is ConceptKind.WEIGHTED_SHARES:
        return False

    concept_lower = concept_name.lower()
    label_lower = label.lower()
    for pattern in _POINT_IN_TIME_PATTERNS:
        pattern_lower = pattern.lower()
        if pattern_lower in concept_lower or pattern_lower in label_lower:
            return True
    return False


def _path_proximity_score(a_path: str, b_path: str) -> int:
    """Number of leading equal path segments between two hierarchy paths.

    Ported from the calculations project's path proximity scoring: quarterly
    ``007.001`` vs annual ``007.003`` → score 1 (same first segment); exact
    match → 2.  Used to disambiguate multiple concepts sharing one name.
    """
    a = a_path.split(".") if a_path else []
    b = b_path.split(".") if b_path else []
    score = 0
    for x, y in zip(a, b):
        if x == y:
            score += 1
        else:
            break
    return score


def _find_quarterly_concept(
    db: Any,
    annual_concept: dict[str, Any],
    cik: str,
    statement_type: str,
) -> dict[str, Any] | None:
    """Find the quarterly concept doc matching an *annual_concept* doc.

    Ported from the calculations project's ``_find_matching_annual_concept``
    / ``_find_quarterly_concept`` (direction reversed: annual → quarterly),
    with the same fallback ladder:

    0. The same line (``line_id``, D-236).
    1. Same ``concept`` name (+ cik + statement_type).  When multiple rows
       share the name, the row whose path shares the most leading segments
       with the annual concept's path wins (path proximity scoring).
    2. Dimensional/segment rows whose names differ between collections
       (e.g. quarterly ``aapl:AmericasSegmentMember`` vs annual
       ``us-gaap:OperatingSegmentsMember``): exact path + cleaned label,
       then label + same first path segment (never crossing into a different
       top-level hierarchy group).
    3. XBRL dimension-member identity (``dimensions.explicitMember``).

    Returns ``None`` when no trustworthy match exists — a wrong match would
    produce a Q4 value under the wrong concept, which must never happen.
    """
    concept = annual_concept.get("concept") or ""
    base: dict[str, Any] = {"cik": cik, "statement_type": statement_type}
    q_col = db["normalized_concepts_quarterly"]

    # ── 0. Same line ──────────────────────────────────────────────────────
    line_id = annual_concept.get("line_id")
    if line_id:
        smap = load_survivor_map(db, cik)
        target_lid = survivor(smap, str(line_id))
        same_line = q_col.find_one(
            {**base, "line_id": {"$in": absorbed_ids(smap, target_lid)}}
        )
        if same_line:
            return same_line

    # ── 1. Same concept name ──────────────────────────────────────────────
    if concept:
        matches = list(q_col.find({**base, "concept": concept}))
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            annual_path = annual_concept.get("path") or ""
            scored = [
                (m, _path_proximity_score(annual_path, m.get("path") or ""))
                for m in matches
            ]
            best_score = max(score for _, score in scored)
            if best_score > 0:
                closest = [m for m, s in scored if s == best_score]
                if len(closest) == 1:
                    return closest[0]
                matches = closest

    # ── 2. Dimensional/segment rows: label + path matching ────────────────
    annual_label = _clean_label(annual_concept.get("label") or "")[0]
    annual_path = annual_concept.get("path") or ""
    if annual_label:
        # Raw labels can carry an XBRL member suffix (e.g.
        # "Net sales\n\n\nus-gaap:ProductMember") — clean BOTH sides before
        # comparing, so a quarterly row at the same path with a member-qualified
        # label still matches the annual row's base label.  Comparison is
        # case-insensitive (observed live: annual "Interest Expense" vs
        # quarterly "Interest expense" — same row, different casing).
        def _label_matches(candidate: dict[str, Any]) -> bool:
            return (
                _clean_label(candidate.get("label") or "")[0].lower()
                == annual_label.lower()
            )

        if annual_path:
            by_path = list(q_col.find({**base, "path": annual_path}))
            for candidate in by_path:
                if _label_matches(candidate):
                    return candidate
            first = annual_path.split(".")[0]
            if first:
                by_prefix = list(
                    q_col.find({**base, "path": {"$regex": f"^{re.escape(first)}\\."}})
                )
                for candidate in by_prefix:
                    if _label_matches(candidate):
                        return candidate

    # ── 3. XBRL dimension-member identity ─────────────────────────────────
    dims = annual_concept.get("dimensions") or {}
    member = dims.get("explicitMember") or annual_concept.get("dimension_member")
    if member:
        candidates = list(q_col.find({**base, "dimensions.explicitMember": member}))
        if not candidates:
            candidates = list(q_col.find({**base, "dimension_member": member}))
        if candidates:
            return candidates[0]

    return None


def _load_q_values(
    db: Any,
    q_oid: ObjectId,
    cik: str,
    fiscal_year: int,
    statement_type: str,
) -> dict[int, dict[str, Any]]:
    """Load the quarterly Q1/Q2/Q3 value docs for a concept, keyed by quarter."""
    rows = list(
        db["concept_values_quarterly"].find(
            {
                "concept_id": q_oid,
                "cik": cik,
                "statement_type": statement_type,
                "reporting_period.fiscal_year": fiscal_year,
                "reporting_period.quarter": {"$in": [1, 2, 3]},
            }
        )
    )
    by_q: dict[int, dict[str, Any]] = {}
    for r in rows:
        q = (r.get("reporting_period") or {}).get("quarter")
        if q in (1, 2, 3):
            by_q[q] = r
    return by_q


def _q4_exists(
    db: Any,
    q_oid: ObjectId,
    cik: str,
    fiscal_year: int,
    statement_type: str,
) -> bool:
    """True when a Q4 (quarter=4) value already exists for this concept."""
    return (
        db["concept_values_quarterly"].find_one(
            {
                "concept_id": q_oid,
                "cik": cik,
                "statement_type": statement_type,
                "reporting_period.fiscal_year": fiscal_year,
                "reporting_period.quarter": 4,
            }
        )
        is not None
    )


def _row_currency(row: dict[str, Any] | None) -> str | None:
    """Return the row's confirmed ISO currency code, or None when unconfirmed."""
    code = str((row or {}).get("currency") or "").strip().upper()
    return code if is_currency_code(code) else None


def _find_q3_ending_cash(
    db: Any,
    cik: str,
    fiscal_year: int,
) -> tuple[float, str | None] | None:
    """Find the Q3 ending cash balance for *cik* and *fiscal_year*.

    Looks for us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents
    or us-gaap:CashAndCashEquivalentsAtCarryingValue in normalized_concepts_quarterly
    and reads quarter=3 value from concept_values_quarterly.
    """
    q_col = db["normalized_concepts_quarterly"]
    qv_col = db["concept_values_quarterly"]

    all_q_concepts = list(q_col.find({"cik": cik}))
    ending_concepts = [
        c
        for c in all_q_concepts
        if is_ending_cash_concept(c.get("concept") or "", c.get("taxonomy_key") or "")
    ]
    ending_concepts.sort(
        key=lambda d: 0 if (d.get("statement_type") or "").lower() == "cashflow" else 1
    )
    for c in ending_concepts:
        cid = c.get("_id")
        if not cid:
            continue
        try:
            oid = cid if isinstance(cid, ObjectId) else ObjectId(str(cid))
        except Exception:
            oid = cid
        row = qv_col.find_one(
            {
                "cik": cik,
                "concept_id": oid,
                "reporting_period.fiscal_year": fiscal_year,
                "reporting_period.quarter": 3,
            }
        )
        if row and isinstance(row.get("value"), (int, float)):
            return float(row["value"]), _row_currency(row)
    return None


def _year_splits(db: Any, cik: str, annual: dict[str, Any]) -> tuple[float, ...]:
    """Ratios of the stock splits since the year of ``annual`` began (D-344)."""
    period = annual.get("reporting_period") or {}
    return ratios_since(load_splits(db, cik), period.get("end_date"))


def _eps_context(
    db: Any, concept: str, cik: str, fiscal_year: int, currency: str
) -> Q4Context:
    """The stored net income and weighted share rows the Q4 EPS of *concept* needs.

    A row in another currency is left out, so the EPS is skipped, never mixed.
    """
    numerators, share_tags = eps_inputs(concept) or ((), ())
    wanted = {
        *numerators,
        *share_tags,
        "ProfitLoss",
        "NetIncomeLossAttributableToNoncontrollingInterest",
    }
    ctx = Q4Context({}, {}, {}, {}, fiscal_year)
    for row in db["normalized_concepts_annual"].find(
        {"cik": cik, "statement_type": "income", "dimension_concept": {"$ne": True}}
    ):
        local = str(row.get("concept") or "").split(":")[-1]
        if local not in wanted or local in ctx.annual_by_local:
            continue
        annual = db["concept_values_annual"].find_one(
            {
                "concept_id": row["_id"],
                "cik": cik,
                "reporting_period.fiscal_year": fiscal_year,
            }
        )
        quarterly = _find_quarterly_concept(db, row, cik, "income")
        if not annual or not quarterly or annual.get("value") is None:
            continue
        q_rows = _load_q_values(db, quarterly["_id"], cik, fiscal_year, "income")
        if any(
            _row_currency(r) not in (None, currency) for r in (annual, *q_rows.values())
        ):
            continue
        ctx.annual_by_local[local] = annual
        ctx.splits = _year_splits(db, cik, annual)
        ctx.q_cid_by_local[local] = quarterly["_id"]
        ctx.q_vals_by_cid[quarterly["_id"]] = {
            q: float(r["value"]) for q, r in q_rows.items()
        }
        ctx.q_evid_by_cid[quarterly["_id"]] = {
            q: evidence_of(r) for q, r in q_rows.items()
        }
    return ctx


def _build_q4_doc(
    *,
    cik: str,
    q_oid: ObjectId,
    statement_type: str,
    fiscal_year: int,
    q4_value: float,
    annual_value_row: dict[str, Any],
    q_rows: dict[int, dict[str, Any]],
    is_point_in_time: bool,
    fallback_end: Any,
    currency: str,
    note: str | None = None,
) -> dict[str, Any]:
    """Build the Q4 concept-value doc matching the pipeline's save schema.

    Mirrors the document shape written by ``upsert_concept_values`` (same
    ``reporting_period`` layout, top-level dimension metadata, currency,
    ``calculated: True``) so downstream consumers can't tell a derived Q4
    from an extracted one except via ``calculated``/``note``.
    """
    rp = annual_value_row.get("reporting_period") or {}
    end = rp.get("end_date")
    if not isinstance(end, datetime):
        end = datetime(
            fallback_end.year,
            fallback_end.month,
            fallback_end.day,
            tzinfo=timezone.utc,
        )
    period_date = rp.get("period_date") or end.strftime("%Y-%m-%d")
    now = datetime.now(tz=timezone.utc)

    # Q4 starts the day after Q3 ends (when Q3 is available).
    start_date: datetime | None = None
    q3 = q_rows.get(3)
    if q3 is not None:
        q3_end = (q3.get("reporting_period") or {}).get("end_date")
        if isinstance(q3_end, datetime):
            start_date = q3_end + timedelta(days=1)

    period_doc: dict[str, Any] = {
        "end_date": end,
        "period_date": period_date,
        "fiscal_year": fiscal_year,
        "quarter": 4,
        "note": (
            note
            if note is not None
            else (
                "Q4 = annual value (point-in-time concept)"
                if is_point_in_time
                else "Q4 calculated from annual 10-K minus Q1-Q3"
            )
        ),
    }
    if start_date is not None:
        period_doc["start_date"] = start_date

    doc: dict[str, Any] = {
        "concept_id": q_oid,
        "cik": cik,
        "statement_type": statement_type,
        "form_type": "10-Q",
        "reporting_period": period_doc,
        "value": q4_value,
        "earning_data": True,
        "created_at": now,
        "dimension_value": bool(annual_value_row.get("dimension_value")),
        "calculated": True,
        "currency": currency,
        # A derived Q4 is not a filing extract: it is computed into the
        # quarterly collection, so it keeps the period-family label.  The
        # annual filing it came from is recorded as provenance instead.
        "form_type": "10-Q",
    }
    if annual_value_row.get("accession_number"):
        doc["accession_number"] = annual_value_row["accession_number"]
    # The derived Q4 lives in the quarterly collection, so `form_type` keeps the
    # period-family label; the accession carried over above already traces it to
    # the annual filing it was derived from.
    # Dimension metadata is copied from the annual value record (same filing).
    for key in ("dimension_member", "dimension_member_label", "dimension_axis"):
        if annual_value_row.get(key):
            doc[key] = annual_value_row[key]
    return doc


def _bump_skip(summary: dict[str, Any], reason: str) -> None:
    reasons = summary["skipped_reasons"]
    reasons[reason] = reasons.get(reason, 0) + 1


def calculate_q4_for_period(
    cik: str,
    period: DetectedPeriod,
    annual_concept_ids: list[str],
    *,
    statement_type: str | None = "income",
    target_statements: list[str] | None = None,
    allow_incomplete: bool = False,
    recalculate: bool = False,
) -> dict[str, Any]:
    """Derive Q4 (quarterly) values from the just-saved annual filing values.

    For every annual concept id in *annual_concept_ids* (the concepts the
    pipeline just saved to ``concept_values_annual``):

    * find the matching quarterly concept (``_find_quarterly_concept``);
    * load Q1/Q2/Q3 from ``concept_values_quarterly`` and the annual value
      from ``concept_values_annual``;
    * point-in-time → Q4 = Annual; flow → Q4 = Annual − (Q1+Q2+Q3);
    * insert into ``concept_values_quarterly`` (skip if Q4 already exists,
      unless *recalculate* — then upsert, write-first).

    *allow_incomplete* (``Q4_ALLOW_INCOMPLETE``) adopts the calculations
    project's treat-missing-as-0 behavior; the default strict mode skips
    concepts with missing inputs so a fabricated Q4 is never stored.

    Never raises for per-concept failures — they are collected in the
    returned summary (observability only).
    """
    db = _database()
    fiscal_year = period.fiscal_year
    a_col = db["normalized_concepts_annual"]
    av_col = db["concept_values_annual"]
    qv_col = db["concept_values_quarterly"]

    summary: dict[str, Any] = {
        "status": "completed",
        "statement_type": statement_type or "all",
        "fiscal_year": fiscal_year,
        "recalculated": recalculate,
        "processed": 0,
        "calculated": 0,  # flow concepts — Q4 = Annual − (Q1+Q2+Q3)
        "point_in_time": 0,  # point-in-time concepts — Q4 = Annual
        "by_statement": {},
        "skipped": 0,
        "skipped_reasons": {},
        "errors": [],
    }

    for cid_str in annual_concept_ids:
        try:
            annual_oid = ObjectId(cid_str)
        except Exception:  # noqa: BLE001 — malformed id, skip
            summary["skipped"] += 1
            _bump_skip(summary, "invalid concept id")
            continue

        annual_concept = a_col.find_one({"_id": annual_oid})
        if not annual_concept:
            summary["skipped"] += 1
            _bump_skip(summary, "annual concept not found")
            continue

        stmt = (
            (annual_concept.get("statement_type") or statement_type or "income")
            .strip()
            .lower()
        )

        # If target_statements is given, filter concepts
        if target_statements and stmt not in target_statements:
            continue
        # If statement_type is given (and target_statements is not), filter by that statement_type
        if statement_type and not target_statements and stmt != statement_type:
            continue

        q_concept = _find_quarterly_concept(db, annual_concept, cik, stmt)
        if not q_concept:
            summary["skipped"] += 1
            _bump_skip(summary, "no matching quarterly concept")
            continue
        q_oid = q_concept["_id"]

        annual_value_row = av_col.find_one(
            {
                "concept_id": annual_oid,
                "cik": cik,
                "statement_type": stmt,
                "reporting_period.fiscal_year": fiscal_year,
            }
        )
        if not annual_value_row:
            summary["skipped"] += 1
            _bump_skip(summary, "no annual value")
            continue

        if not recalculate and _q4_exists(db, q_oid, cik, fiscal_year, stmt):
            summary["skipped"] += 1
            _bump_skip(summary, "Q4 already exists")
            continue

        # Currency safety: Q4 arithmetic never mixes currencies.  The annual
        # row must carry a confirmed code, and every quarterly input used in
        # the subtraction must carry the SAME code (a differing or missing
        # code means the stored period is not comparable — skip the concept,
        # never convert and never fabricate a Q4).
        annual_currency = _row_currency(annual_value_row)
        if annual_currency is None:
            summary["skipped"] += 1
            _bump_skip(summary, "annual value currency not confirmed")
            continue

        q_rows = _load_q_values(db, q_oid, cik, fiscal_year, stmt)
        mismatched = [
            q
            for q, row in q_rows.items()
            if _row_currency(row) not in (None, annual_currency)
        ]
        if mismatched:
            summary["skipped"] += 1
            _bump_skip(summary, "currency mismatch across quarters")
            continue

        annual_value = annual_value_row["value"]
        concept_name = annual_concept.get("concept") or ""
        tkey = annual_concept.get("taxonomy_key") or ""
        label = _clean_label(annual_concept.get("label") or "")[0]

        is_beg_cash = is_beginning_cash_concept(concept_name, tkey)
        is_ending_cash = is_ending_cash_concept(concept_name, tkey)
        is_point_in_time = is_ending_cash or _is_point_in_time_concept(
            concept_name, label, statement_type=stmt
        )

        # a breakdown row holds the kind of value its line item does
        if annual_concept.get("dimension_concept"):
            anc_paths = ancestor_paths(annual_concept.get("path"))
            anc_by_path = (
                {
                    str(d["path"]): d
                    for d in a_col.find(
                        {
                            "cik": cik,
                            "statement_type": stmt,
                            "path": {"$in": anc_paths},
                        },
                        {"concept": 1, "path": 1, "dimension_concept": 1},
                    )
                    if d.get("path")
                }
                if anc_paths
                else {}
            )
            parent_doc = owner_row_of(annual_concept, anc_by_path)
            line = str(
                (parent_doc or {}).get("concept")
                or annual_concept.get("concept_name")
                or concept_name
            )
        else:
            line = concept_name
        kind = ConceptKind.FLOW if stmt == "balancesheet" else classify(line)

        note = None
        derived: dict[str, Any] | None = None
        if kind is ConceptKind.EPS:
            found = (
                None
                if annual_concept.get("dimension_concept")
                else eps_q4(
                    _eps_context(db, line, cik, fiscal_year, annual_currency), line
                )
            )
            if found is None:
                summary["skipped"] += 1
                _bump_skip(summary, "missing net income or shares for EPS")
                continue
            q4_value, derived = found
            note = "Q4 = Q4 net income / Q4 weighted shares"
        elif kind is ConceptKind.WEIGHTED_SHARES:
            # never with a missing quarter, not even in allow_incomplete mode
            shares = (
                q4_weighted_shares(
                    annual_value,
                    *(float(q_rows[q]["value"]) for q in (1, 2, 3)),
                    splits=_year_splits(db, cik, annual_value_row),
                )
                if len(q_rows) == 3
                else None
            )
            if shares is None:
                summary["skipped"] += 1
                _bump_skip(summary, "weighted shares need the year and Q1-Q3")
                continue
            q4_value = shares
            note = "Q4 = 4 x annual - (Q1 + Q2 + Q3) (weighted average)"
        elif is_beg_cash:
            # Rule 1: beginning cash takes Q3 ending cash (never Annual - (Q1+Q2+Q3))
            q3_cash_row = _find_q3_ending_cash(db, cik, fiscal_year)
            if q3_cash_row is None:
                summary["skipped"] += 1
                _bump_skip(summary, "missing Q3 ending cash")
                continue
            q3_cash, q3_cash_currency = q3_cash_row
            if q3_cash_currency not in (None, annual_currency):
                summary["skipped"] += 1
                _bump_skip(summary, "Q3 ending cash currency mismatch")
                continue
            q4_value = q3_cash
            is_point_in_time = True
            note = "Q4 = Q3 ending cash (beginning cash snapshot)"
        elif is_point_in_time:
            # Rule 2: ending cash remains unchanged as extracted: Q4 = Annual (never Annual - (Q1+Q2+Q3))
            q4_value = annual_value
        else:
            q1 = q_rows.get(1)
            q2 = q_rows.get(2)
            q3 = q_rows.get(3)
            if not allow_incomplete:
                missing = [
                    f"Q{q}" for q, row in ((1, q1), (2, q2), (3, q3)) if row is None
                ]
                if missing:
                    summary["skipped"] += 1
                    _bump_skip(summary, f"missing {'/'.join(missing)}")
                    continue
            q4_value = q4_from_annual(
                annual_value,
                q1["value"] if q1 else 0.0,
                q2["value"] if q2 else 0.0,
                q3["value"] if q3 else 0.0,
            )

        try:
            doc = _build_q4_doc(
                cik=cik,
                q_oid=q_oid,
                statement_type=stmt,
                fiscal_year=fiscal_year,
                q4_value=q4_value,
                annual_value_row=annual_value_row,
                q_rows=q_rows,
                is_point_in_time=is_point_in_time,
                fallback_end=period.period_end,
                currency=annual_currency,
                note=note,
            )
            if derived is not None:
                doc["derived"] = derived
            if recalculate:
                # Write-first upsert on the exact unique-index key
                # (cik, concept_id, fiscal_year, quarter) — replaces a stale
                # Q4 in place, no delete-before-write window.
                qv_col.update_one(
                    {
                        "cik": cik,
                        "concept_id": q_oid,
                        "reporting_period.fiscal_year": fiscal_year,
                        "reporting_period.quarter": 4,
                    },
                    {"$set": doc},
                    upsert=True,
                )
            else:
                qv_col.insert_one(doc)
        except Exception as exc:  # noqa: BLE001 — per-concept, never fails the run
            summary["errors"].append(f"{concept_name} FY{fiscal_year}: {exc}")
            continue

        summary["processed"] += 1
        summary["by_statement"].setdefault(stmt, {"calculated": 0, "point_in_time": 0})
        if is_point_in_time:
            summary["point_in_time"] += 1
            summary["by_statement"][stmt]["point_in_time"] += 1
        else:
            summary["calculated"] += 1
            summary["by_statement"][stmt]["calculated"] += 1

    logger.info(
        "calculate_q4_for_period: CIK %s FY%d (%s) — %d flow + %d point-in-time "
        "Q4 value(s), %d skipped, %d error(s)",
        cik,
        fiscal_year,
        statement_type,
        summary["calculated"],
        summary["point_in_time"],
        summary["skipped"],
        len(summary["errors"]),
    )
    return summary
