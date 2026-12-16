"""Centralized MongoDB client and database factory (Stage 4 C4).

Provides a thread-safe process-wide ``MongoClient`` cache keyed by
``(uri, server_selection_timeout_ms)`` with ``atexit`` cleanup, plus an
uncached factory for callers that manage their own ``close()`` lifecycle.
"""

from __future__ import annotations

import atexit
import threading
from typing import Any

import pymongo
from pymongo import MongoClient
from pymongo.database import Database

from gotham.infrastructure.config.settings import Settings
from gotham.infrastructure.storage.mongo.freeze_guard import GuardedMongoClient

_ORIGINAL_MONGO_CLIENT: Any = pymongo.MongoClient
_PYMONGO_CLIENT: Any = pymongo.MongoClient
_LOCK = threading.Lock()
_CLIENTS: dict[tuple[str, int | None], MongoClient[Any]] = {}
_ATEXIT_REGISTERED = False


def _resolve_uri(uri: str | None, settings: Settings | None) -> str:
    if uri:
        return uri
    cfg = settings if settings is not None else Settings.from_env()
    return cfg.mongodb_uri


def _resolve_db_name(name: str | None, settings: Settings | None) -> str:
    if name:
        return name
    cfg = settings if settings is not None else Settings.from_env()
    return cfg.database_name


def create_mongo_client(
    uri: str | None = None,
    *,
    settings: Settings | None = None,
    server_selection_timeout_ms: int | None = None,
) -> MongoClient[Any]:
    """Create a fresh, uncached ``MongoClient`` for callers owning ``close()``."""
    resolved_uri = _resolve_uri(uri, settings)
    kwargs: dict[str, Any] = {}
    if server_selection_timeout_ms is not None:
        kwargs["serverSelectionTimeoutMS"] = server_selection_timeout_ms
    # A replaced pymongo.MongoClient (mongomock in tests) is used as it is
    client_class: Any = pymongo.MongoClient
    if client_class is _PYMONGO_CLIENT:
        client_class = GuardedMongoClient
    return client_class(resolved_uri, **kwargs)


def get_mongo_client(
    uri: str | None = None,
    *,
    settings: Settings | None = None,
    server_selection_timeout_ms: int | None = None,
) -> MongoClient[Any]:
    """Return a shared, thread-safe ``MongoClient`` for ``(uri, timeout)``.

    If ``pymongo.MongoClient`` has been monkeypatched (e.g. with ``mongomock``
    in tests), bypasses the cache so test doubles never leak across tests.
    """
    global _ATEXIT_REGISTERED
    resolved_uri = _resolve_uri(uri, settings)
    if pymongo.MongoClient is not _ORIGINAL_MONGO_CLIENT:
        return create_mongo_client(
            resolved_uri,
            server_selection_timeout_ms=server_selection_timeout_ms,
        )

    key = (resolved_uri, server_selection_timeout_ms)
    with _LOCK:
        client = _CLIENTS.get(key)
        if client is None:
            client = create_mongo_client(
                resolved_uri,
                server_selection_timeout_ms=server_selection_timeout_ms,
            )
            _CLIENTS[key] = client
            if not _ATEXIT_REGISTERED:
                atexit.register(close_all_clients)
                _ATEXIT_REGISTERED = True
        return client


def get_database(
    name: str | None = None,
    *,
    uri: str | None = None,
    settings: Settings | None = None,
    server_selection_timeout_ms: int | None = None,
) -> Database[Any]:
    """Return a PyMongo ``Database`` handle using the shared client factory."""
    resolved_db = _resolve_db_name(name, settings)
    client = get_mongo_client(
        uri,
        settings=settings,
        server_selection_timeout_ms=server_selection_timeout_ms,
    )
    return client[resolved_db]


def close_all_clients() -> None:
    """Close and clear all cached ``MongoClient`` instances."""
    with _LOCK:
        clients = list(_CLIENTS.values())
        _CLIENTS.clear()
    for client in clients:
        try:
            client.close()
        except Exception:  # noqa: BLE001 — best-effort during shutdown
            pass


__all__ = [
    "close_all_clients",
    "create_mongo_client",
    "get_database",
    "get_mongo_client",
]
