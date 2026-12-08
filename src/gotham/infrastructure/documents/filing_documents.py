"""Filing-document fetching as one adapter (D-140).

The earnings pipeline's ``EarningsDocuments`` port: HTTP fetches (SEC-aware),
the headless-browser fallbacks and SGML unwrapping. Each member looks the
function up on its module at call time.
"""

from __future__ import annotations

from typing import Any

from gotham.infrastructure.documents import (
    browser_fetch,
    filing_store,
    html,
    http_fetch,
)


class FilingDocuments:
    """Fetch and unwrap filing documents."""

    @property
    def MIN_CONTENT_CHARS(self) -> int:  # noqa: N802 — mirrors the constant
        return html.MIN_CONTENT_CHARS

    def get(self, *args: Any, **kwargs: Any) -> Any:
        return http_fetch.get(*args, **kwargs)

    def get_binary(self, *args: Any, **kwargs: Any) -> Any:
        return http_fetch.get_binary(*args, **kwargs)

    def is_sec_url(self, url: str) -> bool:
        return http_fetch.is_sec_url(url)

    def strip_sgml_wrapper(self, text: str) -> str:
        return html.strip_sgml_wrapper(text)

    def fetch_binary(self, *args: Any, **kwargs: Any) -> Any:
        return browser_fetch.fetch_binary(*args, **kwargs)

    def fetch_binary_curl(self, *args: Any, **kwargs: Any) -> Any:
        return browser_fetch.fetch_binary_curl(*args, **kwargs)

    def fetch_page_js(self, *args: Any, **kwargs: Any) -> Any:
        return browser_fetch.fetch_page_js(*args, **kwargs)

    def load_stored(self, *args: Any, **kwargs: Any) -> Any:
        return filing_store.load_document(*args, **kwargs)

    def store(self, *args: Any, **kwargs: Any) -> Any:
        return filing_store.store_document(*args, **kwargs)
