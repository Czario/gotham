"""The ``HttpGateway`` adapter (F2, D-137): ``requests`` plus headless rendering.

Application code (company profiles) reaches HTTP only through
``application.ports.HttpGateway``. Requests to SEC hosts first take a token
from the process-wide SEC rate limiter (KB-27, D-131); other hosts are fetched
as before.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

import requests

from gotham.infrastructure.documents.url_policy import is_sec_url
from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter


class RequestsHttpGateway:
    """``HttpGateway`` over ``requests.get`` and ``browser_fetch.fetch_page_js``."""

    def get(
        self,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 30,
        **kwargs: Any,
    ) -> requests.Response:
        if is_sec_url(url):
            _global_rate_limiter.acquire()
        return requests.get(url, headers=dict(headers or {}), timeout=timeout, **kwargs)

    def render_page(self, url: str) -> str:
        from gotham.infrastructure.documents.browser_fetch import fetch_page_js

        return fetch_page_js(url)
