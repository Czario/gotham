from __future__ import annotations

import logging
import os
import subprocess

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

from gotham.infrastructure.config import earnings as _config
from gotham.infrastructure.config.earnings import HTTP_TIMEOUT
from gotham.infrastructure.documents.url_policy import (
    BlockedUrlError,
    UrlPolicy,
    default_policy,
)
from gotham.infrastructure.config.settings import sec_user_agent_or

logger = logging.getLogger(__name__)

_SEC_USER_AGENT = "earning-agents data-pipeline@truegrids.com"

_BROWSER_HEADERS = {
    "Accept-Language": "en-US,en;q=0.9",
}

_BINARY_HEADERS = {
    "Accept": "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_BLOCKED_RESOURCE_TYPES = frozenset({"media", "font", "websocket", "eventsource"})

MAX_REDIRECTS = 5
_REDIRECT_MARKER = "[gotham] redirect_url="


def _route_guard(policy: UrlPolicy, blocked_types: frozenset[str] = frozenset()):
    """A Playwright route handler: abort blocked resource types and any request
    (navigation, redirect hop or subresource) the URL policy refuses (SEC-2).
    Results are cached per origin for the life of the handler."""
    seen: dict[str, bool] = {}

    def handler(route) -> None:
        request = route.request
        if request.resource_type in blocked_types:
            route.abort()
            return
        url = request.url
        origin = url.split("/", 3)[:3]
        key = "/".join(origin)
        if key not in seen:
            try:
                policy.check(url)
                seen[key] = True
            except BlockedUrlError as exc:
                logger.warning("Browser request refused: %s", exc)
                seen[key] = False
        if seen[key]:
            route.continue_()
        else:
            route.abort("blockedbyclient")

    return handler


def _launch_sandboxed_chromium(playwright, *, extra_args: list[str] | None = None):
    """Launch headless Chromium with OS sandboxing enabled whenever supported."""
    args = list(extra_args or [])
    uid = os.geteuid() if hasattr(os, "geteuid") else "n/a"
    can_sandbox = not hasattr(os, "geteuid") or os.geteuid() != 0
    if can_sandbox:
        try:
            browser = playwright.chromium.launch(
                headless=True, chromium_sandbox=True, args=args
            )
            logger.info(
                "Chromium sandbox started (mode=external_ir, chromium_sandbox=True, uid=%s)",
                uid,
            )
            return browser
        except PlaywrightError as exc:
            logger.warning(
                "Chromium sandbox NOT started (mode=external_ir, uid=%s): %s — "
                "falling back to chromium_sandbox=False",
                uid,
                exc,
            )
    else:
        logger.warning(
            "Chromium sandbox NOT started (mode=external_ir, uid=%s/root) — "
            "falling back to chromium_sandbox=False",
            uid,
        )
    return playwright.chromium.launch(headless=True, args=args)


def fetch_page_js(url: str) -> str:
    """Fetch a JavaScript-rendered page using sandboxed Playwright headless Chromium.

    Returns the fully rendered HTML, or an empty string on failure (or when
    the URL policy refuses the page).
    """
    try:
        policy = default_policy()
        policy.check(url)
        from gotham.infrastructure.verification.sec_html_gate import (
            close_thread_playwright,
        )

        close_thread_playwright()
        with sync_playwright() as playwright:
            browser = _launch_sandboxed_chromium(playwright)
            try:
                # Keep Chromium's native User-Agent so UA and TLS fingerprint stay consistent.
                context = browser.new_context(
                    extra_http_headers=_BROWSER_HEADERS,
                    service_workers="block",
                )
                context.route("**/*", _route_guard(policy, _BLOCKED_RESOURCE_TYPES))
                context.route_web_socket("**/*", lambda ws: ws.close())
                page = context.new_page()
                page.set_extra_http_headers(_BROWSER_HEADERS)
                page.goto(url, timeout=HTTP_TIMEOUT * 1_000)
                page.wait_for_load_state("networkidle", timeout=HTTP_TIMEOUT * 1_000)
                return page.content()
            finally:
                browser.close()
    except BlockedUrlError as exc:
        logger.warning("Playwright fetch refused for %s: %s", url, exc)
        return ""
    except PlaywrightTimeout:
        logger.warning("Playwright timeout for %s", url)
        return ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("Playwright error for %s: %s", url, exc)
        return ""


def fetch_binary(url: str, *, referer: str | None = None) -> bytes:
    """Download a binary document through a sandboxed headless browser context.

    Some investor-relations CDNs reject or stall ordinary requests but serve
    the same file to a browser.  Returning bytes keeps this useful for PDFs
    without trying to interpret the document in the browser.
    """
    try:
        policy = default_policy()
        policy.check(url)
        from gotham.infrastructure.verification.sec_html_gate import (
            close_thread_playwright,
        )

        close_thread_playwright()
        with sync_playwright() as playwright:
            browser = _launch_sandboxed_chromium(playwright, extra_args=[])
            try:
                # Do not spoof a fixed browser version here.  Chromium's native
                # UA matches its actual network fingerprint.
                context = browser.new_context(
                    extra_http_headers=_BINARY_HEADERS,
                    service_workers="block",
                )
                context.route("**/*", _route_guard(policy))
                context.route_web_socket("**/*", lambda ws: ws.close())
                page = context.new_page()
                goto_options = {
                    "wait_until": "commit",
                    "timeout": HTTP_TIMEOUT * 1_000,
                }
                if referer:
                    goto_options["referer"] = referer
                response = page.goto(url, **goto_options)
                if response is None or not response.ok:
                    logger.warning(
                        "Playwright binary fetch returned HTTP %s for %s",
                        response.status if response is not None else "no response",
                        url,
                    )
                    return b""
                body = response.body()
                if len(body) > _config.DOCUMENT_FETCH_MAX_BYTES:
                    logger.warning(
                        "Playwright binary fetch larger than %s bytes for %s",
                        _config.DOCUMENT_FETCH_MAX_BYTES,
                        url,
                    )
                    return b""
                return body
            finally:
                # Keep browser cleanup inside the Playwright lifecycle.
                browser.close()
    except BlockedUrlError as exc:
        logger.warning("Playwright binary fetch refused for %s: %s", url, exc)
        return b""
    except PlaywrightTimeout:
        logger.warning("Playwright binary fetch timeout for %s", url)
        return b""
    except Exception as exc:  # noqa: BLE001
        logger.warning("Playwright binary fetch error for %s: %s", url, exc)
        return b""


def fetch_binary_curl(url: str, *, sec: bool = False) -> bytes:
    """Download a binary document with the system curl transport.

    For non-SEC assets the curl User-Agent is intentionally left alone.  A
    manually supplied Chrome User-Agent is not equivalent to a browser TLS
    fingerprint and causes some CDNs to stall the response (Adobe is one
    example).  SEC still receives its required descriptive User-Agent.

    SEC-2 (D-72): https only (``--proto``), the URL after ``--``, connected to
    the address the policy checked (``--resolve``), redirects followed here
    with a check per hop (at most ``MAX_REDIRECTS``), size capped.
    """
    policy = default_policy()
    max_bytes = _config.DOCUMENT_FETCH_MAX_BYTES
    try:
        for _ in range(MAX_REDIRECTS + 1):
            pinned = policy.check(url)
            command = [
                "curl",
                "--fail",
                "--verbose",
                "--http1.1",
                "--proto",
                "=https",
                "--max-time",
                str(HTTP_TIMEOUT),
                "--max-filesize",
                str(max_bytes),
                *pinned.curl_resolve(),
                "--write-out",
                "%{stderr}\n" + _REDIRECT_MARKER + "%{redirect_url}\n",
                "--header",
                "Accept: application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
                "--header",
                "Accept-Language: en-US,en;q=0.9",
            ]
            if sec:
                # KB-23: SEC_USER_AGENT when set
                command.extend(["--user-agent", sec_user_agent_or(_SEC_USER_AGENT)])
            command.extend(["--", url])
            result = subprocess.run(
                command,
                capture_output=True,
                timeout=HTTP_TIMEOUT + 5,
                check=False,
            )
            stderr = result.stderr.decode(errors="replace")
            redirect = ""
            kept = []
            for line in stderr.splitlines():
                if line.startswith(_REDIRECT_MARKER):
                    redirect = line[len(_REDIRECT_MARKER) :].strip()
                else:
                    kept.append(line)
            trace = "\n".join(kept).strip()
            if trace:
                # OBS-4 (D-107): the transport trace is for debugging only
                logger.debug("curl PDF fetch trace for %s:\n%s", url, trace)
            if result.returncode != 0:
                logger.warning("curl binary fetch failed for %s", url)
                return b""
            if redirect:
                url = redirect
                continue
            if len(result.stdout) > max_bytes:
                logger.warning(
                    "curl binary fetch larger than %s bytes for %s", max_bytes, url
                )
                return b""
            return result.stdout
        logger.warning(
            "curl binary fetch: more than %s redirects for %s", MAX_REDIRECTS, url
        )
        return b""
    except BlockedUrlError as exc:
        logger.warning("curl binary fetch refused for %s: %s", url, exc)
        return b""
    except Exception as exc:  # noqa: BLE001
        logger.warning("curl binary fetch error for %s: %s", url, exc)
        return b""
