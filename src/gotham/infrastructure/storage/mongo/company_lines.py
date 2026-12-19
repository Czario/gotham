"""The ``company_lines`` collection: the lasting id of every statement line (D-236)."""

from __future__ import annotations

from typing import Any

from pymongo import ASCENDING

__all__ = ["COLLECTION", "MongoCompanyLinesRepo"]

COLLECTION = "company_lines"


class MongoCompanyLinesRepo:
    def __init__(self, db: Any):
        self.db = db

    def rows(self, cik: str, statement_type: str, cadence: str) -> list[dict]:
        return list(
            self.db[f"normalized_concepts_{cadence}"].find(
                {"cik": cik, "statement_type": statement_type}
            )
        )

    def lines(self, cik: str, statement_type: str) -> list[dict]:
        return list(
            self.db[COLLECTION].find(
                {"cik": cik, "statement_type": statement_type}, {"_id": 0}
            )
        )

    def stamp_row(self, cadence: str, row_id: Any, fields: dict) -> bool:
        result = self.db[f"normalized_concepts_{cadence}"].update_one(
            {"_id": row_id, "line_id": {"$exists": False}}, {"$set": fields}
        )
        return bool(result.matched_count)

    def move_row(self, cadence: str, row_id: Any, fields: dict) -> None:
        self.db[f"normalized_concepts_{cadence}"].update_one(
            {"_id": row_id}, {"$set": fields}
        )

    def ensure_indexes(self) -> None:
        collection = self.db[COLLECTION]
        collection.create_index([("line_id", ASCENDING)], unique=True)
        collection.create_index([("cik", ASCENDING), ("statement_type", ASCENDING)])

    def save_lines(self, lines: list[dict]) -> None:
        if not lines:
            return
        self.ensure_indexes()
        collection = self.db[COLLECTION]
        for line in lines:
            collection.update_one(
                {"line_id": line["line_id"]}, {"$set": line}, upsert=True
            )
