"""The ``company_lines`` collection: the lasting id of every statement line (D-236)."""

from __future__ import annotations

from typing import Any

from pymongo import ASCENDING

__all__ = ["COLLECTION", "MongoCompanyLinesRepo"]

COLLECTION = "company_lines"
#: metric cases the rules left open, one document per company and metric (D-245)
REVIEWS = "metric_reviews"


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

    def figures(self, cik: str, cadence: str) -> list[dict]:
        return list(
            self.db[f"concept_values_{cadence}"].find(
                {"cik": cik, "dimension_value": {"$ne": True}},
                {
                    "concept_id": 1,
                    "value": 1,
                    "reporting_period": 1,
                    "calculated": 1,
                    "reported_concept": 1,
                },
            )
        )

    def all_figures(self, cik: str, cadence: str) -> list[dict]:
        return list(
            self.db[f"concept_values_{cadence}"].find(
                {"cik": cik},
                {
                    "concept_id": 1,
                    "dimensional_concept_id": 1,
                    "dimension_value": 1,
                    "value": 1,
                    "reporting_period": 1,
                    "calculated": 1,
                    "source": 1,
                },
            )
        )

    def save_metrics(self, cik: str, metrics: dict[str, dict]) -> None:
        collection = self.db[COLLECTION]
        collection.update_many(
            {
                "cik": cik,
                "metrics": {"$exists": True},
                "merged_into": None,
                "line_id": {"$nin": list(metrics)},
            },
            {"$unset": {"metrics": ""}},
        )
        for line_id, fields in metrics.items():
            collection.update_one(
                {"cik": cik, "line_id": line_id}, {"$set": {"metrics": fields}}
            )

    def reviews(self, cik: str) -> list[dict]:
        return list(self.db[REVIEWS].find({"cik": cik}, {"_id": 0}))

    def save_reviews(self, cik: str, reviews: list[dict]) -> None:
        collection = self.db[REVIEWS]
        settled = {
            "cik": cik,
            "metric_key": {"$nin": [r["metric_key"] for r in reviews]},
        }
        collection.delete_many({**settled, "answer": None})
        # what an admin answered stays, so that it can be seen and taken back
        collection.update_many(settled, {"$set": {"periods": [], "latest": False}})
        if reviews:
            collection.create_index(
                [("cik", ASCENDING), ("metric_key", ASCENDING)], unique=True
            )
        for review in reviews:
            collection.replace_one(
                {"cik": cik, "metric_key": review["metric_key"]}, review, upsert=True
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
