"""Centralized Redis client factory and message serializer (Stage 4 C4)."""

from __future__ import annotations

import json
from typing import Any

from redis import Redis

from gotham.infrastructure.config.earnings import REDIS_URL
from gotham.infrastructure.config.settings import Settings


def get_redis_client(
    redis_url: str | None = None,
    *,
    socket_timeout: float | None = None,
    socket_connect_timeout: float = 10,
    decode_responses: bool = True,
    settings: Settings | None = None,
) -> Redis:
    """Return a Redis client connected to ``redis_url`` or configured ``REDIS_URL``."""
    url = redis_url or (settings.redis_url if settings is not None else REDIS_URL)
    kwargs: dict[str, Any] = {
        "decode_responses": decode_responses,
        "socket_connect_timeout": socket_connect_timeout,
    }
    if socket_timeout is not None:
        kwargs["socket_timeout"] = socket_timeout
    return Redis.from_url(url, **kwargs)


def blocking_redis_client(redis_url: str, *, connect_timeout: float = 10) -> Redis:
    """A client for blocking pops and pub/sub: no socket-level deadline
    (``socket_timeout=None``) so BLMOVE can wait the full poll timeout; a short
    connect timeout so a bad URL fails fast. The URL is used as given
    (C13, D-69)."""
    return Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=connect_timeout,
        socket_timeout=None,
    )


def serialize_message(payload: dict[str, Any]) -> str:
    """Serialize a payload dict to a JSON string for the Redis queue."""
    return json.dumps(payload)


__all__ = ["blocking_redis_client", "get_redis_client", "serialize_message"]
