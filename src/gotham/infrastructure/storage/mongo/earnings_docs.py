from __future__ import annotations

import logging
from typing import Optional

from pymongo import MongoClient
from pymongo.collection import Collection

from gotham.infrastructure.config.earnings import (
    MONGODB_COLLECTION,
    MONGODB_DB,
    MONGODB_URI,
)
from gotham.infrastructure.storage.mongo.client import get_mongo_client

logger = logging.getLogger(__name__)

_client: Optional[MongoClient] = None


def _close_client() -> None:
    """Close the module-level Mongo client at interpreter shutdown."""
    global _client
    if _client is not None:
        try:
            _client.close()
        except Exception:  # noqa: BLE001 — best-effort during shutdown
            pass
        _client = None


def get_collection() -> Collection:
    """Return the earnings MongoDB collection, reusing the shared client."""
    client = _client if _client is not None else get_mongo_client(MONGODB_URI)
    return client[MONGODB_DB][MONGODB_COLLECTION]


_MONGO_MAX_RETRIES: int = 3
_MONGO_RETRY_BASE_DELAY: float = 0.5  # seconds; doubles on each retry


def find_existing(ticker: str, fiscal_year: int, quarter: str) -> Optional[dict]:
    """Return an existing earnings document if present, else None."""
    doc_id = f"{ticker}_{fiscal_year}_{quarter}"
    return get_collection().find_one({"_id": doc_id})
