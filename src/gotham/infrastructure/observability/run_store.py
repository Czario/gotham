"""Run records in MongoDB ``pipeline_runs`` (OBS-3, D-82)."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

RUNS_COLLECTION = "pipeline_runs"


class MongoRunStore:
    def __init__(self, db: Any) -> None:
        self._collection = db[RUNS_COLLECTION]

    def insert(self, record: Mapping[str, Any]) -> None:
        self._collection.insert_one(dict(record))

    def find(self, query: Mapping[str, Any]) -> Iterable[dict[str, Any]]:
        return self._collection.find(dict(query), sort=[("ended", -1)])


__all__ = ["RUNS_COLLECTION", "MongoRunStore"]
