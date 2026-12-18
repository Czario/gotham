"""Configuration errors and the SEC rate limiter's wait."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from gotham.infrastructure.config import mongodb
from gotham.infrastructure.config.settings import Settings, env_bool, parse_llm_prices
from gotham.infrastructure.sec import rate_limiter
from gotham.infrastructure.storage.mongo import client as mongo_client


def test_a_strict_flag_left_empty_keeps_its_default(monkeypatch):
    monkeypatch.setenv("SOME_FLAG", "")
    assert env_bool("SOME_FLAG", default=True, strict=True) is True


def test_a_malformed_price_names_the_entry():
    with pytest.raises(ValueError, match=r"'m=1' must be model=in:out"):
        parse_llm_prices("m=1")


def test_an_unknown_provider_has_no_model_name():
    with pytest.raises(ValueError, match="Unsupported LLM_PROVIDER 'openai'"):
        Settings().get_model_name("openai")


def test_database_config_needs_a_uri_and_a_name(monkeypatch):
    monkeypatch.delenv("MONGODB_URI")
    with pytest.raises(RuntimeError, match="MONGODB_URI"):
        mongodb.DatabaseConfig()
    monkeypatch.delenv("DATABASE_NAME")
    with pytest.raises(RuntimeError, match="DATABASE_NAME"):
        mongodb.DatabaseConfig("mongodb://x")


class FakeClient:
    def __init__(self) -> None:
        self.closed = False
        self.admin = SimpleNamespace(command=lambda name: {"ok": 1})

    def __getitem__(self, name: str) -> str:
        return f"db:{name}"

    def close(self) -> None:
        self.closed = True


def test_database_config_connects_hands_out_the_database_and_disconnects(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(mongo_client, "create_mongo_client", lambda uri: client)
    config = mongodb.DatabaseConfig("mongodb://x", "normalize_data")
    assert config.get_database() == "db:normalize_data"  # connects on first use
    config.disconnect()
    assert client.closed


def test_a_failed_connection_is_reported_not_raised(monkeypatch, capsys):
    def refuse(uri: str) -> Any:
        raise OSError("refused")

    monkeypatch.setattr(mongo_client, "create_mongo_client", refuse)
    config = mongodb.DatabaseConfig("mongodb://x", "normalize_data")
    assert config.connect() is False
    assert "Database connection failed: refused" in capsys.readouterr().out


def test_the_limiter_waits_for_a_token_when_the_bucket_is_empty(monkeypatch):
    limiter = rate_limiter.RateLimiter(rate=8.0)
    limiter._tokens = 0.0
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        limiter._tokens = 1.0  # the bucket refills while we wait

    monkeypatch.setattr(rate_limiter.time, "sleep", sleep)
    limiter.acquire()
    assert len(waits) == 1 and 0 < waits[0] <= 1 / 8.0
