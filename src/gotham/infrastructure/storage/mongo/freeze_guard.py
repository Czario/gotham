"""Stops writes to frozen financial data, whichever pipeline or script makes them.

Every client from ``create_mongo_client`` hands out guarded collections for the
financial data. A write that would change frozen data is skipped and logged; the
rest of the same operation goes through, so a new filing still loads its new
period even though it repeats older, frozen ones.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Mapping
from typing import Any

from bson import ObjectId
from pymongo import (
    DeleteMany,
    DeleteOne,
    InsertOne,
    MongoClient,
    ReplaceOne,
    UpdateMany,
    UpdateOne,
)
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.results import (
    BulkWriteResult,
    DeleteResult,
    InsertManyResult,
    InsertOneResult,
    UpdateResult,
)

from gotham.domain.freeze import period_is_frozen, row_is_frozen, written_before_freeze

logger = logging.getLogger(__name__)

_VALUES = {"concept_values_annual": "annually", "concept_values_quarterly": "quarterly"}
_ROWS = {
    "normalized_concepts_annual": "annually",
    "normalized_concepts_quarterly": "quarterly",
}
_GUIDANCE = "guidance_values"
GUARDED_COLLECTIONS = frozenset({*_VALUES, *_ROWS, _GUIDANCE})

# Guidance fields that record what happened later, not what the company guided
_GUIDANCE_BOOKKEEPING = {"result", "is_current", "updated_at"}


def _field(document: Mapping[str, Any], path: str) -> Any:
    """Read ``a.b`` from a nested document or from a dotted filter key."""
    if path in document:
        return document[path]
    value: Any = document
    for part in path.split("."):
        if not isinstance(value, Mapping):
            return None
        value = value.get(part)
    return value


def _is_bookkeeping(name: str, update: Any) -> bool:
    """Updates that add to a record without changing what is in it."""
    if not isinstance(update, Mapping):
        return False
    if name in _ROWS:
        added = update.get("$addToSet")
        return set(update) == {"$addToSet"} and set(added or {}) == {"aliases"}
    if name == _GUIDANCE:
        return set(update) == {"$set"} and set(update["$set"]) <= _GUIDANCE_BOOKKEEPING
    return False


class GuardedWrites:
    """Mixed into a PyMongo (or mongomock) collection to protect frozen data."""

    name: str
    database: Any

    # -- decisions ---------------------------------------------------------

    def _states(self, cik: Any, cache: dict[Any, list[Any]]) -> list[Any]:
        if cik not in cache:
            cache[cik] = list(self.database["freeze_states"].find({"scope.cik": cik}))
        return cache[cik]

    def _nothing_frozen(self) -> bool:
        return self.database["freeze_states"].find_one({}, {"_id": 1}) is None

    def _is_frozen(
        self, document: Mapping[str, Any], cache: dict[Any, list[Any]]
    ) -> bool:
        cik = _field(document, "cik")
        if not isinstance(cik, str):
            return False
        states = self._states(cik, cache)
        if not states:
            return False
        record_id = document.get("_id")
        written_at = (
            record_id.generation_time if isinstance(record_id, ObjectId) else None
        )
        statement = _field(document, "statement_type")
        if self.name in _ROWS:
            return row_is_frozen(
                states,
                statement_type=statement,
                period_type=_ROWS[self.name],
                written_at=written_at,
            )
        if self.name == _GUIDANCE:
            period_key = "period"
            period_type = (
                "annually"
                if _field(document, "period.period_type") == "annual"
                else "quarterly"
            )
            if written_before_freeze(states, written_at):
                return True
        else:
            period_key = "reporting_period"
            period_type = _VALUES[self.name]
        return period_is_frozen(
            states,
            statement_type=statement,
            period_type=period_type,
            fiscal_year=_field(document, f"{period_key}.fiscal_year"),
            quarter=_field(document, f"{period_key}.quarter"),
        )

    def _skipped(self, action: str, count: int) -> None:
        logger.warning(
            "Frozen data: skipped %s of %d document(s) in %s", action, count, self.name
        )

    def _new_documents(self, documents: list[Any]) -> list[Any]:
        """The documents that may be inserted. New hierarchy rows always may."""
        if self.name in _ROWS or self._nothing_frozen():
            return documents
        cache: dict[Any, list[Any]] = {}
        # An _id not stored yet says nothing about when the data was written
        allowed = [
            d
            for d in documents
            if not self._is_frozen({k: v for k, v in d.items() if k != "_id"}, cache)
        ]
        if len(allowed) < len(documents):
            self._skipped("insert", len(documents) - len(allowed))
        return allowed

    def _narrow(
        self,
        query: Any,
        *,
        action: str,
        many: bool,
        update: Any = None,
        upsert: bool = False,
    ) -> Any:
        """``query`` without the frozen documents, or None to skip the write."""
        if _is_bookkeeping(self.name, update) or self._nothing_frozen():
            return query
        matched = list(self.find(query))  # type: ignore[attr-defined]
        cache: dict[Any, list[Any]] = {}
        if not matched:
            if upsert and not self._new_documents([self._upserted(query, update)]):
                return None
            return query
        frozen = [d["_id"] for d in matched if self._is_frozen(d, cache)]
        if not frozen:
            return query
        if len(frozen) == len(matched):
            self._skipped(action, len(frozen) if many else 1)
            return None
        if many:
            self._skipped(action, len(frozen))
        return {"$and": [query, {"_id": {"$nin": frozen}}]}

    @staticmethod
    def _upserted(query: Any, update: Any) -> dict[str, Any]:
        """Roughly the document an upsert that matches nothing would create."""
        document = {k: v for k, v in (query or {}).items() if not k.startswith("$")}
        if isinstance(update, Mapping):
            operators = [k for k in update if k.startswith("$")]
            if not operators:
                document.update(update)
            document.update(update.get("$setOnInsert") or {})
            document.update(update.get("$set") or {})
        return document

    # -- guarded writes ----------------------------------------------------

    def insert_one(self, document: Any, *args: Any, **kwargs: Any) -> Any:
        if self._new_documents([document]):
            return super().insert_one(document, *args, **kwargs)  # type: ignore[misc]
        return InsertOneResult(document.setdefault("_id", ObjectId()), True)

    def insert_many(self, documents: Any, *args: Any, **kwargs: Any) -> Any:
        documents = list(documents)
        allowed = self._new_documents(documents)
        if len(allowed) == len(documents):
            return super().insert_many(documents, *args, **kwargs)  # type: ignore[misc]
        if allowed:
            super().insert_many(allowed, *args, **kwargs)  # type: ignore[misc]
        # Callers pair the ids with their input, so keep one per document
        return InsertManyResult(
            [d.setdefault("_id", ObjectId()) for d in documents], True
        )

    def update_one(
        self, filter: Any, update: Any, upsert: bool = False, *args: Any, **kwargs: Any
    ) -> Any:
        query = self._narrow(
            filter, action="update", many=False, update=update, upsert=upsert
        )
        if query is None:
            return UpdateResult({"n": 0, "nModified": 0}, True)
        return super().update_one(query, update, upsert, *args, **kwargs)  # type: ignore[misc]

    def update_many(
        self, filter: Any, update: Any, upsert: bool = False, *args: Any, **kwargs: Any
    ) -> Any:
        query = self._narrow(
            filter, action="update", many=True, update=update, upsert=upsert
        )
        if query is None:
            return UpdateResult({"n": 0, "nModified": 0}, True)
        return super().update_many(query, update, upsert, *args, **kwargs)  # type: ignore[misc]

    def replace_one(
        self,
        filter: Any,
        replacement: Any,
        upsert: bool = False,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        query = self._narrow(
            filter, action="replace", many=False, update=replacement, upsert=upsert
        )
        if query is None:
            return UpdateResult({"n": 0, "nModified": 0}, True)
        return super().replace_one(query, replacement, upsert, *args, **kwargs)  # type: ignore[misc]

    def delete_one(self, filter: Any, *args: Any, **kwargs: Any) -> Any:
        query = self._narrow(filter, action="delete", many=False)
        if query is None:
            return DeleteResult({"n": 0}, True)
        return super().delete_one(query, *args, **kwargs)  # type: ignore[misc]

    def delete_many(self, filter: Any, *args: Any, **kwargs: Any) -> Any:
        query = self._narrow(filter, action="delete", many=True)
        if query is None:
            return DeleteResult({"n": 0}, True)
        return super().delete_many(query, *args, **kwargs)  # type: ignore[misc]

    def find_one_and_update(
        self, filter: Any, update: Any, *args: Any, **kwargs: Any
    ) -> Any:
        query = self._narrow(
            filter,
            action="update",
            many=False,
            update=update,
            upsert=bool(kwargs.get("upsert")),
        )
        if query is None:
            return None
        return super().find_one_and_update(query, update, *args, **kwargs)  # type: ignore[misc]

    def find_one_and_replace(
        self, filter: Any, replacement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        query = self._narrow(
            filter,
            action="replace",
            many=False,
            update=replacement,
            upsert=bool(kwargs.get("upsert")),
        )
        if query is None:
            return None
        return super().find_one_and_replace(query, replacement, *args, **kwargs)  # type: ignore[misc]

    def find_one_and_delete(self, filter: Any, *args: Any, **kwargs: Any) -> Any:
        query = self._narrow(filter, action="delete", many=False)
        if query is None:
            return None
        return super().find_one_and_delete(query, *args, **kwargs)  # type: ignore[misc]

    def bulk_write(self, requests: Any, *args: Any, **kwargs: Any) -> Any:
        allowed = [op for op in map(self._guard_operation, requests) if op is not None]
        if allowed:
            return super().bulk_write(allowed, *args, **kwargs)  # type: ignore[misc]
        return BulkWriteResult(
            {
                "nInserted": 0,
                "nMatched": 0,
                "nModified": 0,
                "nRemoved": 0,
                "nUpserted": 0,
            },
            True,
        )

    def _guard_operation(self, operation: Any) -> Any:
        if isinstance(operation, InsertOne):
            return operation if self._new_documents([operation._doc]) else None
        if isinstance(operation, (UpdateOne, UpdateMany, ReplaceOne)):
            query = self._narrow(
                operation._filter,
                action="update",
                many=isinstance(operation, UpdateMany),
                update=operation._doc,
                upsert=bool(operation._upsert),
            )
        elif isinstance(operation, (DeleteOne, DeleteMany)):
            query = self._narrow(
                operation._filter,
                action="delete",
                many=isinstance(operation, DeleteMany),
            )
        else:
            raise TypeError(f"Unsupported bulk operation: {type(operation).__name__}")
        if query is None:
            return None
        guarded = copy.copy(operation)
        guarded._filter = query
        return guarded


class GuardedCollection(GuardedWrites, Collection):  # type: ignore[type-arg,misc]
    pass


class GuardedDatabase(Database):  # type: ignore[type-arg]
    def __getitem__(self, name: str) -> Any:
        if name in GUARDED_COLLECTIONS:
            return GuardedCollection(self, name)
        return super().__getitem__(name)


class GuardedMongoClient(MongoClient):  # type: ignore[type-arg]
    def __getitem__(self, name: str) -> Any:
        return GuardedDatabase(self, name)


__all__ = ["GUARDED_COLLECTIONS", "GuardedMongoClient", "GuardedWrites"]
