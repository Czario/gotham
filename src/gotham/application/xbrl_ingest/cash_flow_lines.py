"""Cash flow lines a period has that no filing reports for it (D-147, D-211).

* beginning cash balance = ending balance - the period's change in cash
* free cash flow = operating cash flow - capital spending (quarters only)

Both are computed from the period's stored values and written only with a
verified derivation of those inputs. A filing's own opening-balance line is
not stored (it repeats the closing line's tag), so a fiscal year gets its
beginning balance here too.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from gotham.domain.concepts.placement import has_placement, place
from gotham.domain.statements.balance_lines import beginning_label
from gotham.domain.statements.derivation import derivation, evidence_of, is_balance

BEGINNING_BALANCE = (
    "custom:CashCashEquivalentsAndRestrictedCashAndCashEquivalentsBeginningBalances"
)
FREE_CASH_FLOW = "system:FreeCashFlow"
_OPERATING = (
    "us-gaap:NetCashProvidedByUsedInOperatingActivities",
    "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
)
_CAPEX = (
    "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
    "us-gaap:PaymentsToAcquireProductiveAssets",
)


def _first(rows: dict[str, tuple], names: tuple[str, ...]) -> Optional[tuple]:
    return next((rows[n] for n in names if n in rows), None)


def free_cash_flow(figures: Mapping[str, float]) -> Optional[float]:
    """Operating cash flow less capital spending, from the figures by tag."""
    operating = next((figures[n] for n in _OPERATING if n in figures), None)
    capex = next((figures[n] for n in _CAPEX if n in figures), None)
    return None if operating is None or capex is None else operating - abs(capex)


def _with_restricted(pair: tuple[dict, dict]) -> bool:
    """Whether the figure counts restricted cash, by the tag it was reported under."""
    value, row = pair
    return "Restricted" in str(value.get("reported_concept") or row.get("concept"))


def _input(role: str, row: dict) -> dict[str, Any]:
    return {"role": role, "value": row["value"], "evidence": evidence_of(row)}


def add_cash_flow_lines(
    values: Any, concepts: Any, cik: str, fiscal_year: int, quarter: Optional[int]
) -> None:
    """Write the beginning balance and free cash flow of one stored quarter.

    ``quarter=None`` is the fiscal year itself: only its beginning balance.
    """
    if quarter is not None and quarter not in (1, 2, 3, 4):
        return
    period = {
        "cik": cik,
        "statement_type": "cashflow",
        "reporting_period.fiscal_year": fiscal_year,
        "reporting_period.quarter": quarter,
        "dimension_value": {"$ne": True},
    }
    stored = list(values.find(period))
    docs = {
        d["_id"]: d
        for d in concepts.find({"_id": {"$in": [v["concept_id"] for v in stored]}})
    }
    rows = {
        docs[v["concept_id"]]["concept"]: (v, docs[v["concept_id"]])
        for v in stored
        if v["concept_id"] in docs and isinstance(v.get("value"), (int, float))
    }

    endings = [
        pair
        for name, pair in rows.items()
        if name.startswith("us-gaap:Cash") and is_balance(evidence_of(pair[0]))
    ]
    change = next(
        (
            pair
            for name, pair in rows.items()
            if name.startswith("us-gaap:Cash") and "PeriodIncreaseDecrease" in name
        ),
        None,
    )
    if endings and change:
        # D-256: the change counts restricted cash or not, and so must the balance
        restricted = _with_restricted(change)
        ending = min(endings, key=lambda pair: _with_restricted(pair) != restricted)
        label = beginning_label(ending[1].get("label"))
        _store(
            values,
            concepts,
            (BEGINNING_BALANCE, label, ending[1], ending[1].get("path")),
            ending[0],
            ending[0]["value"] - change[0]["value"],
            derivation(
                "beginning_balance",
                [_input("ending", ending[0]), _input("change", change[0])],
            ),
        )

    if quarter is None:
        return
    operating, capex = _first(rows, _OPERATING), _first(rows, _CAPEX)
    if operating and capex:
        _store(
            values,
            concepts,
            (FREE_CASH_FLOW, "Free Cash Flow", operating[1], "005.001"),
            operating[0],
            operating[0]["value"] - abs(capex[0]["value"]),
            derivation(
                "free_cash_flow",
                [_input("operating", operating[0]), _input("capex", capex[0])],
            ),
        )


def _assign_line_id(concepts: Any, cik: str) -> None:
    """Ensure newly inserted derived cash-flow rows get a lasting ``line_id``."""
    db = getattr(concepts, "database", None)
    col_name = str(getattr(concepts, "name", "") or "")
    if db is None or col_name not in (
        "normalized_concepts_annual",
        "normalized_concepts_quarterly",
    ):
        return
    cadence = "annual" if col_name.endswith("_annual") else "quarterly"
    try:
        from gotham.application.normalization.filing_lines import keep_company_lines
        from gotham.application.normalization.runtime import runtime

        keep_company_lines(runtime().company_lines(db), cik, "cashflow", cadence)
    except Exception:
        # Unit tests that do not install the full normalization runtime may skip this.
        return


def _store(
    values: Any,
    concepts: Any,
    line: tuple[str, str, dict, Optional[str]],
    source: dict,
    value: float,
    derived: Optional[dict],
) -> None:
    if derived is None:
        return
    name, label, anchor, path = line
    key = {
        "cik": source["cik"],
        "statement_type": "cashflow",
        "concept": name,
        "dimension_concept": False,
    }
    doc = concepts.find_one(key)
    if doc is None:
        skipped = {
            "_id",
            "aliases",
            "canonical_concept",
            "concept_id",
            "dimension",
            "parent_concept",
            "parent_path",
            "parent_concept_id",
            "line_id",
        }
        new = {k: v for k, v in anchor.items() if k not in skipped}
        new.update(key, label=label, path=path, abstract=False)
        rows = list(concepts.find({"cik": source["cik"], "statement_type": "cashflow"}))
        # the anchor's own slot is taken: never share a (path, order_key)
        if not has_placement(new["path"], new.get("order_key")) or any(
            r.get("path") == new["path"] and r.get("order_key") == new["order_key"]
            for r in rows
        ):
            place(new, rows)
        concept_id = concepts.insert_one(new).inserted_id
        _assign_line_id(concepts, str(source["cik"]))
    else:
        concept_id = doc["_id"]
        if not doc.get("line_id"):
            _assign_line_id(concepts, str(source["cik"]))
        # a label this code wrote before D-211 ("..., beginning balances")
        if str(doc.get("label") or "").endswith(", beginning balances"):
            concepts.update_one({"_id": concept_id}, {"$set": {"label": label}})
    period = source.get("reporting_period") or {}
    values.update_one(
        {
            "cik": source["cik"],
            "concept_id": concept_id,
            "reporting_period.fiscal_year": period.get("fiscal_year"),
            "reporting_period.quarter": period.get("quarter"),
        },
        {
            "$set": {
                "value": value,
                "derived": derived,
                "calculated": True,
                "statement_type": "cashflow",
                "form_type": source.get("form_type"),
                "accession_number": source.get("accession_number"),
                "reporting_period": period,
                "dimension_value": False,
            },
            "$setOnInsert": {"created_at": datetime.now(timezone.utc)},
            # calculated here: no filing reported it, so it has no history (D-282)
            "$unset": dict.fromkeys(
                ("as_reported", "revisions", "is_revised", "revised_info"), ""
            ),
        },
        upsert=True,
    )
