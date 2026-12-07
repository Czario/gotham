"""Thin HTTP client used by nodes that fetch raw documents.

Centralises headers, timeout handling, and error normalisation so nodes do not
import ``requests`` directly.  Two header presets are provided:

- ``SEC_HEADERS``  — programmatic User-Agent required by SEC EDGAR.
- ``BROWSER_HEADERS`` — generic browser headers for non-SEC HTML pages.
- ``PDF_HEADERS`` — minimal headers for static binary assets.

Public functions
----------------
head(url) -> requests.Response
    Issue a HEAD request and return the response.
get(url, *, sec=False) -> requests.Response
    Issue an HTML GET request, automatically choosing the correct header preset.
get_binary(url, *, sec=False) -> requests.Response
    Issue a static binary GET without spoofing a browser User-Agent.

Every request goes through the SEC-2 URL policy (``url_policy``, D-72):
https only, public addresses only, optional host allow list. Redirects are
followed here (at most ``MAX_REDIRECTS``), checking each hop, and bodies are
capped at ``DOCUMENT_FETCH_MAX_BYTES``.
"""

from __future__ import annotations

from urllib.parse import urljoin

import requests

from gotham.domain.filings.sec_identity import DEFAULT_SEC_USER_AGENT
from gotham.infrastructure.config import earnings as _config
from gotham.infrastructure.config.earnings import HTTP_TIMEOUT
from gotham.infrastructure.documents.url_policy import (
    BlockedUrlError,
    default_policy,
    is_sec_url,
)
from gotham.infrastructure.config.settings import sec_user_agent_or
from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter

__all__ = ["BlockedUrlError", "get", "get_binary", "head", "is_sec_url"]

MAX_REDIRECTS = 5

# SEC EDGAR requires a descriptive, non-browser User-Agent with contact info.
SEC_HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_SEC_USER_AGENT,
    "Accept-Encoding": "gzip, deflate",
}

# Generic browser User-Agent for non-SEC pages.
BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Static assets should not be sent with a spoofed browser User-Agent.  Some
# CDNs treat a Chrome UA from a plain HTTP client differently from the browser
# TLS fingerprint it normally comes with and leave the request hanging.
PDF_HEADERS: dict[str, str] = {
    "Accept": "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
}


def _sec_headers() -> dict[str, str]:
    """``SEC_HEADERS`` with ``SEC_USER_AGENT`` when set (KB-23, D-115)."""
    return {
        **SEC_HEADERS,
        "User-Agent": sec_user_agent_or(),
    }


def _request(method: str, url: str, *, headers: dict[str, str]) -> requests.Response:
    """One request with policy checks on every hop and a size cap.

    Raises ``BlockedUrlError`` (a ``ValueError``) for a refused URL, too many
    redirects or an oversize body; ``requests.RequestException`` on network
    errors.
    """
    policy = default_policy()
    max_bytes = _config.DOCUMENT_FETCH_MAX_BYTES
    for _ in range(MAX_REDIRECTS + 1):
        policy.check(url)
        if is_sec_url(url):
            _global_rate_limiter.acquire()  # KB-27: shared SEC bucket
        response = requests.request(
            method,
            url,
            headers=headers,
            timeout=HTTP_TIMEOUT,
            allow_redirects=False,
            stream=True,
        )
        location = response.headers.get("location")
        if response.is_redirect and location:
            response.close()
            url = urljoin(url, location)
            continue
        if method != "HEAD":
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                response.close()
                raise BlockedUrlError(f"response larger than {max_bytes} bytes")
            body = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                body += chunk
                if len(body) > max_bytes:
                    response.close()
                    raise BlockedUrlError(f"response larger than {max_bytes} bytes")
            response._content = bytes(body)
            response._content_consumed = True
        return response
    raise BlockedUrlError(f"more than {MAX_REDIRECTS} redirects")


def head(url: str) -> requests.Response:
    """Send a HEAD request with browser headers and return the response.

    Raises ``requests.RequestException`` on network errors and
    ``BlockedUrlError`` for a URL the policy refuses.
    """
    return _request("HEAD", url, headers=BROWSER_HEADERS)


def get(url: str, *, sec: bool = False) -> requests.Response:
    """Send a GET request and return the response.

    Parameters
    ----------
    url:
        Target URL.
    sec:
        When ``True``, send SEC-compliant headers instead of browser headers.

    Raises ``requests.RequestException`` on network errors and
    ``BlockedUrlError`` for a URL the policy refuses.
    """
    headers = _sec_headers() if sec else BROWSER_HEADERS
    return _request("GET", url, headers=headers)


def get_binary(url: str, *, sec: bool = False) -> requests.Response:
    """Fetch a static binary document with the smallest useful header set.

    HTML pages benefit from browser headers, but PDF downloads do not need
    JavaScript, cookies, or a spoofed browser identity.  Keeping this separate
    from :func:`get` also avoids changing the HTML fetching behavior.
    """
    headers = _sec_headers() if sec else PDF_HEADERS
    response = _request("GET", url, headers=headers)
    response.raise_for_status()
    return response
