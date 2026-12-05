"""Unit tests for Stage 4 C4 centralized MongoDB and Redis client factories."""

from __future__ import annotations

from unittest.mock import MagicMock

import mongomock
import pymongo
import pytest
from redis import Redis

from gotham.infrastructure.config.settings import Settings
from gotham.infrastructure.storage.mongo import client as mongo_factory
from gotham.infrastructure.storage.mongo import (
    earnings_docs,
    earnings_values,
    filings_guidance,
    guidance_store,
    validation_reports,
)
from gotham.infrastructure.storage.redis import client as redis_client_mod
from gotham.infrastructure.storage.redis import queue as redis_queue_mod


def test_mongo_factory_caches_by_uri_and_timeout_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[tuple[str, dict[str, object]]] = []

    class _FakeClient:
        def __init__(self, uri: str, **kwargs: object) -> None:
            self.uri = uri
            self.kwargs = kwargs
            self.closed = False
            created.append((uri, kwargs))

        def __getitem__(self, name: str) -> dict[str, str]:
            return {"db": name, "uri": self.uri}

        def close(self) -> None:
            self.closed = True

    mongo_factory.close_all_clients()
    monkeypatch.setattr(pymongo, "MongoClient", _FakeClient)
    monkeypatch.setattr(mongo_factory, "_ORIGINAL_MONGO_CLIENT", _FakeClient)
    try:
        c1 = mongo_factory.get_mongo_client("mongodb://host-a:27017")
        c2 = mongo_factory.get_mongo_client("mongodb://host-a:27017")
        c3 = mongo_factory.get_mongo_client(
            "mongodb://host-a:27017", server_selection_timeout_ms=1000
        )
        c4 = mongo_factory.create_mongo_client("mongodb://host-a:27017")

        assert c1 is c2
        assert c3 is not c1
        assert c4 is not c1
        assert len(created) == 3
        assert created[1][1] == {"serverSelectionTimeoutMS": 1000}

        mongo_factory.close_all_clients()
        assert c1.closed is True  # type: ignore[attr-defined]
        assert c3.closed is True  # type: ignore[attr-defined]
        assert c4.closed is False  # type: ignore[attr-defined]
    finally:
        mongo_factory.close_all_clients()


def test_mongo_factory_bypasses_cache_when_pymongo_monkeypatched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def _fake_ctor(uri: str, **kwargs: object) -> mongomock.MongoClient:  # type: ignore[type-arg]
        calls.append(uri)
        return mongomock.MongoClient()

    monkeypatch.setattr(pymongo, "MongoClient", _fake_ctor)
    c1 = mongo_factory.get_mongo_client("mongodb://mock:27017")
    c2 = mongo_factory.get_mongo_client("mongodb://mock:27017")
    assert c1 is not c2
    assert len(calls) == 2


def test_get_database_uses_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str]] = []

    class _FakeClient:
        def __init__(self, uri: str, **kwargs: object) -> None:
            self.uri = uri

        def __getitem__(self, name: str) -> tuple[str, str]:
            seen.append((self.uri, name))
            return (self.uri, name)

    monkeypatch.setattr(pymongo, "MongoClient", _FakeClient)
    settings = Settings(
        mongodb_uri="mongodb://settings-host:27017",
        database_name="custom_db",
    )
    handle = mongo_factory.get_database(settings=settings)
    assert handle == ("mongodb://settings-host:27017", "custom_db")
    assert seen == [("mongodb://settings-host:27017", "custom_db")]


def test_storage_modules_delegate_to_shared_mongo_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_client = mongomock.MongoClient()
    monkeypatch.setattr(pymongo, "MongoClient", lambda *a, **k: mock_client)
    monkeypatch.setattr(earnings_docs, "_client", None)
    monkeypatch.setattr(earnings_values, "_client", None)

    assert earnings_docs.get_collection().database.client is mock_client
    assert earnings_values._get_client() is mock_client
    assert filings_guidance._get_db().client is mock_client
    assert guidance_store._get_db().client is mock_client
    store = validation_reports.build_report_store()
    assert store is not None
    assert store._collection.database.client is mock_client


def test_redis_factories_share_single_implementation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    sentinel = MagicMock(name="redis_client")

    def _fake_from_url(url: str, **kwargs: object) -> MagicMock:
        calls.append((url, kwargs))
        return sentinel

    monkeypatch.setattr(Redis, "from_url", staticmethod(_fake_from_url))

    settings = Settings(redis_url="redis://custom-redis:6379/2")
    r1 = redis_client_mod.get_redis_client(settings=settings)
    r2 = redis_queue_mod.get_redis_client("redis://queue-redis:6379/1")

    assert r1 is sentinel
    assert r2 is sentinel
    assert calls[0] == (
        "redis://custom-redis:6379/2",
        {"decode_responses": True, "socket_connect_timeout": 10},
    )
    assert calls[1] == (
        "redis://queue-redis:6379/1",
        {"decode_responses": True, "socket_connect_timeout": 10},
    )


def test_ticker_resolver_loads_companies_via_mongo_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gotham.infrastructure.sec import ticker_resolver

    mock_client = mongomock.MongoClient()
    mock_client["normalize_data"]["companies"].insert_one(
        {
            "cik": "34088",
            "ticker_symbol": "XOM",
            "name": "Exxon Mobil",
            "market_info": {"tickers": ["XOM", "XOM-ALT"]},
        }
    )
    monkeypatch.setattr(pymongo, "MongoClient", lambda *a, **k: mock_client)
    monkeypatch.setattr(ticker_resolver, "_ticker_to_cik", {})
    monkeypatch.setattr(ticker_resolver, "_cik_to_ticker", {})
    monkeypatch.setattr(ticker_resolver, "_cik_to_name", {})
    monkeypatch.setattr(ticker_resolver, "_loaded", False)
    monkeypatch.setattr(
        "gotham.infrastructure.sec.ticker_resolver.requests.get",
        MagicMock(side_effect=RuntimeError("offline")),
    )

    ticker_resolver._load()
    assert ticker_resolver._ticker_to_cik["XOM"] == "0000034088"
    assert ticker_resolver._ticker_to_cik["XOM-ALT"] == "0000034088"
    assert ticker_resolver._cik_to_ticker["0000034088"] == "XOM"
