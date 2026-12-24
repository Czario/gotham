"""Share figures and the stock splits that came after them (D-344)."""

from __future__ import annotations

from typing import Any, Optional

from gotham.domain.statements.stock_splits import Split, load_splits

__all__ = ["FIELD", "MongoStockSplitsRepo"]

#: on a value: the figure after later splits, beside the filed ``value``
FIELD = "split_adjusted"
_COMPANIES = "companies"


class MongoStockSplitsRepo:
    def __init__(self, db: Any):
        self.db = db

    def splits(self, cik: str) -> tuple[Split, ...]:
        return load_splits(self.db, cik)

    def share_rows(self, cik: str, cadence: str) -> list[dict]:
        return list(
            self.db[f"normalized_concepts_{cadence}"].find(
                {"cik": cik, "statement_type": {"$in": ["income", "balancesheet"]}},
                {
                    "concept": 1,
                    "concept_name": 1,
                    "dimension_concept": 1,
                    "line_id": 1,
                    "statement_type": 1,
                    "label": 1,
                },
            )
        )

    def values(self, cik: str, cadence: str, row_ids: list[Any]) -> list[dict]:
        wanted = {"$in": row_ids}
        return list(
            self.db[f"concept_values_{cadence}"].find(
                {
                    "cik": cik,
                    "$or": [
                        {"concept_id": wanted},
                        {"dimensional_concept_id": wanted},
                    ],
                },
                {
                    "concept_id": 1,
                    "dimensional_concept_id": 1,
                    "value": 1,
                    "reporting_period": 1,
                    "accession_number": 1,
                    "filing_date": 1,
                    "revised_info.revised_by_accession": 1,
                    "revised_info.revised_filing_date": 1,
                    "calculated": 1,
                    "source": 1,
                    FIELD: 1,
                },
            )
        )

    def save(
        self, cadence: str, records: dict[Any, Optional[dict]], *, cik: str
    ) -> None:
        collection = self.db[f"concept_values_{cadence}"]
        for key, record in records.items():
            change = {"$set": {FIELD: record}} if record else {"$unset": {FIELD: ""}}
            collection.update_one({"_id": key, "cik": cik}, change)

    def save_company_splits(self, cik: str, splits: list[dict]) -> None:
        change = (
            {"$set": {"stock_splits": splits}}
            if splits
            else {"$unset": {"stock_splits": ""}}
        )
        self.db[_COMPANIES].update_one({"cik": cik}, change)
