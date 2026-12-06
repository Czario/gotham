"""Development disk-cache wrappers for LLM clients (Stage 4 C5).

The key is the model tag (``provider:model_id``, after overrides), the
bound tools' schemas (HAR-14, D-95: the same prompt with another toolset is
another call) and the prompt.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

_cache_pool: dict[str, Any] = {}
_cache_pool_lock = threading.Lock()


def get_disk_cache(cache_dir: str) -> Any:
    """Return the process-wide ``diskcache.Cache`` for *cache_dir*."""
    import diskcache  # imported lazily so non-dev envs need not install it

    with _cache_pool_lock:
        cache = _cache_pool.get(cache_dir)
        if cache is None:
            cache = diskcache.Cache(cache_dir)
            _cache_pool[cache_dir] = cache
        return cache


def _tools_key(tools: Any) -> str:
    """A stable digest of the bound tools' provider schemas."""
    from gotham.harness.tools.schema import to_openai_tools

    schemas = to_openai_tools(list(tools or []))
    raw = json.dumps(schemas, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


class CachedLLM:
    """Transparent disk-cache wrapper supporting both text and tool-calling LLMs."""

    def __init__(
        self, llm: Any, model_tag: str, cache_dir: str, *, tools_key: str = ""
    ) -> None:
        self._llm = llm
        self._model_tag = model_tag
        self._cache_dir = cache_dir
        self._tools_key = tools_key
        self._cache = get_disk_cache(cache_dir)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._llm, name)

    def bind_tools(self, tools: Any, **kwargs: Any) -> CachedLLM:
        """Bind a toolset, keeping the cache in front of the bound model."""
        return CachedLLM(
            self._llm.bind_tools(tools, **kwargs),
            self._model_tag,
            self._cache_dir,
            tools_key=_tools_key(tools),
        )

    def _cache_key(self, prompt: Any) -> str:
        payload = f"{self._model_tag}\n{self._tools_key}\n{prompt}"
        return hashlib.sha256(payload.encode()).hexdigest()

    def invoke(self, prompt: Any) -> Any:
        key = self._cache_key(prompt)
        if key in self._cache:
            logger.debug("LLM cache HIT  [%s] key=%s", self._model_tag, key[:12])
            return self._cache[key]
        logger.debug("LLM cache MISS [%s] key=%s", self._model_tag, key[:12])
        response = self._llm.invoke(prompt)
        self._cache[key] = response
        return response


__all__ = ["CachedLLM", "get_disk_cache"]
