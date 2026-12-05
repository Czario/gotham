"""Shared SEC EDGAR HTTP client (Stage 4, C3).

Provides one rate-limited, retrying HTTP client for SEC EDGAR requests while
preserving per-caller ``User-Agent`` headers (unified in Stage 5, KB-23).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Mapping, Optional

import requests

from gotham.infrastructure.sec.rate_limiter import RateLimiter, _global_rate_limiter

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class SecHttpClient:
    """Rate-limited, retrying HTTP client for SEC EDGAR endpoints."""

    def __init__(
        self,
        *,
        user_agent: str,
        timeout: float = 30.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        rate_limiter: Optional[RateLimiter] = None,
        session: Optional[requests.Session] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        default_headers: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.backoff_base = backoff_base
        self._limiter = rate_limiter or _global_rate_limiter
        self._session = session or requests.Session()
        self._sleep = sleep_fn
        self._headers: dict[str, str] = {
            "User-Agent": user_agent,
            "Accept-Encoding": "gzip, deflate",
        }
        if default_headers:
            self._headers.update(default_headers)

    @property
    def rate_limiter(self) -> RateLimiter:
        return self._limiter

    def get(
        self,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
    ) -> requests.Response:
        """Perform a rate-limited GET request with retries on 429/5xx/network errors."""
        req_headers = dict(self._headers)
        if headers:
            req_headers.update(headers)
        req_timeout = self.timeout if timeout is None else timeout
        attempts = (self.max_retries if retries is None else max(0, retries)) + 1

        last_exc: Optional[Exception] = None
        for attempt in range(attempts):
            self._limiter.acquire()
            try:
                resp = self._session.get(url, headers=req_headers, timeout=req_timeout)
            except requests.RequestException as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    self._sleep(self.backoff_base * (2**attempt))
                    continue
                raise

            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt + 1 < attempts:
                retry_after = resp.headers.get("Retry-After")
                delay = (
                    float(retry_after)
                    if retry_after and retry_after.isdigit()
                    else self.backoff_base * (2**attempt)
                )
                logger.debug(
                    "SEC HTTP %s for %s (attempt %d/%d); retrying in %.1fs",
                    resp.status_code,
                    url,
                    attempt + 1,
                    attempts,
                    delay,
                )
                self._sleep(delay)
                continue

            return resp

        assert last_exc is not None
        raise last_exc

    def get_json(
        self,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
    ) -> Any:
        """GET *url*, raise for non-2xx status, and decode JSON."""
        resp = self.get(url, headers=headers, timeout=timeout, retries=retries)
        resp.raise_for_status()
        return resp.json()
