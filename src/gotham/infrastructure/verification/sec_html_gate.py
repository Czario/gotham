"""Verify reported values and extract visual 2D DOM snapshots via headless Chromium."""

from __future__ import annotations

import atexit
import hashlib
import logging
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Collection, Iterable
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from soupsieve import SelectorSyntaxError
from playwright.sync_api import Error as PlaywrightError, sync_playwright

from gotham.domain.concepts.aliases import (
    GROSS_PROFIT_COST_LOCALS,
    GROSS_PROFIT_REVENUE_LOCALS,
)
from gotham.domain.periods.fiscal import (
    ANNUAL_REPORT_FORMS,
    cumulative_cashflow_quarter,
)
from gotham.domain.errors import ConfigError
from gotham.infrastructure.config.settings import require_chromium_sandbox
from gotham.infrastructure.config.settings import sec_user_agent_or
from gotham.domain.errors import (  # noqa: F401  (re-export, D-140)
    SignVerificationError,
)

logger = logging.getLogger(__name__)


_HIDDEN_STYLE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|"
    r"opacity\s*:\s*(?:0+(?:\.0+)?|\.0+)(?=\s*(?:!important)?\s*(?:;|$))|"
    r"font-size\s*:\s*0+(?:\.0+)?(?:px|em|rem|pt|%)?(?=\s*(?:!important)?\s*(?:;|$))|"
    r"clip(?:-path)?\s*:\s*(?!none(?:\s|;|$)))",
    re.IGNORECASE,
)

# SEC EDGAR prohibits executable <script> tags in submitted filings (EDGAR Filer
# Manual Vol. II § 5.2.2.2), but www.sec.gov's Akamai CDN edge proxy injects an
# empty-body root-relative Bot Manager telemetry <script> (and optional /akam/
# <noscript> pixel) immediately before </body></html> when serving .htm files.
# Executing that CDN sensor script triggers an outbound telemetry POST that
# trips connect-src 'none'. Strip only that exact end-of-document CDN wrapper.
_SEC_CDN_TELEMETRY_TAIL = re.compile(
    r"<script(?:\s+type=[\"\x27](?:text|application)/javascript[\"\x27])?"
    r"\s+src=[\"\x27]/(?!Archives/)(?:[A-Za-z0-9_-]+/){4,}[A-Za-z0-9_-]+[\"\x27]"
    r"(?:\s+type=[\"\x27](?:text|application)/javascript[\"\x27])?\s*>\s*</script>"
    r"(?:\s*<noscript>\s*<img\s+src=[\"\x27]https://(?:www\.)?sec\.gov/akam/[^\"\x27]+[\"\x27][^>]*/?>\s*</noscript>)?"
    r"(?=\s*</body>\s*</html>(?:\s*</text>\s*</document>)?\s*\Z)",
    re.IGNORECASE | re.DOTALL,
)


def strip_sec_cdn_telemetry(html: str) -> str:
    """Remove SEC.gov Akamai CDN edge-injected telemetry tag at document tail."""
    if not html:
        return html
    return _SEC_CDN_TELEMETRY_TAIL.sub("", html, count=1)


_SNAPSHOT_CACHE_LOCK = threading.Lock()
_SNAPSHOT_CACHE: OrderedDict[str, dict[str, Any]] = OrderedDict()
_SNAPSHOT_CACHE_MAX = 6

_BROWSER_TLS = threading.local()
_ALL_TLS_ENTRIES_LOCK = threading.Lock()
_ALL_TLS_ENTRIES: list[dict[str, Any]] = []
_MAX_WARM_CONTEXTS = 50


def _close_browser_entry(entry: dict[str, Any]) -> None:
    browser = entry.pop("browser", None)
    pw = entry.pop("pw", None)
    entry["uses"] = 0
    if browser is not None:
        try:
            browser.close()
        except Exception:
            pass
    if pw is not None:
        try:
            pw.stop()
        except Exception:
            pass


def _cleanup_all_warm_browsers() -> None:
    with _ALL_TLS_ENTRIES_LOCK:
        entries = list(_ALL_TLS_ENTRIES)
        _ALL_TLS_ENTRIES.clear()
    for entry in entries:
        _close_browser_entry(entry)


atexit.register(_cleanup_all_warm_browsers)


def _get_tls_entry() -> dict[str, Any]:
    entry = getattr(_BROWSER_TLS, "entry", None)
    if entry is None:
        entry = {"pw": None, "browser": None, "uses": 0}
        _BROWSER_TLS.entry = entry
        with _ALL_TLS_ENTRIES_LOCK:
            _ALL_TLS_ENTRIES.append(entry)
    return entry


def get_thread_playwright() -> Any:
    """Return (or start) the current thread's shared Playwright sync instance."""
    entry = _get_tls_entry()
    if entry.get("pw") is None:
        entry["pw"] = sync_playwright().start()
    return entry["pw"]


def close_thread_playwright() -> None:
    """Close any warm browser and Playwright sync loop on the current thread."""
    entry = getattr(_BROWSER_TLS, "entry", None)
    if entry is not None:
        _close_browser_entry(entry)


class ChromiumUnavailableError(ConfigError):
    """Headless Chromium could not start at all, so no value can be verified
    and every write would be withheld; the startup probe raises it (SH-3, D-79)."""


class ChromiumSandboxRequiredError(ConfigError):
    """Chromium's OS sandbox is required (``REQUIRE_CHROMIUM_SANDBOX``, default
    on) but could not start, so untrusted HTML is not rendered (SH-2, D-78)."""


def _sandbox_required_error(uid: Any, reason: str) -> ChromiumSandboxRequiredError:
    return ChromiumSandboxRequiredError(
        f"Chromium OS sandbox could not start (uid={uid}): {reason}. "
        "Untrusted HTML is not rendered without it; run as a non-root user with "
        "the seccomp profile (docker/chrome-seccomp.json), or set "
        "REQUIRE_CHROMIUM_SANDBOX=0 to allow the unsandboxed fallback."
    )


def _get_warm_unscripted_browser() -> Any:
    """Return a thread-local warm headless Chromium browser (isolated per context)."""
    entry = _get_tls_entry()
    browser = entry.get("browser")
    if browser is not None and entry.get("uses", 0) < _MAX_WARM_CONTEXTS:
        try:
            if browser.is_connected():
                entry["uses"] += 1
                return browser
        except Exception:
            pass

    if entry.get("browser") is not None:
        try:
            entry["browser"].close()
        except Exception:
            pass
        entry["browser"] = None
    pw = get_thread_playwright()
    uid = os.geteuid() if hasattr(os, "geteuid") else "n/a"
    sandbox_active = False
    required = require_chromium_sandbox()
    try:
        # Use the Chromium OS sandbox. Without it (root, no user namespaces) the
        # unsandboxed fallback is allowed only with REQUIRE_CHROMIUM_SANDBOX=0.
        can_try_sandbox = hasattr(os, "geteuid") and os.geteuid() != 0
        if required and not can_try_sandbox:
            raise _sandbox_required_error(uid, "running as root")
        if can_try_sandbox:
            try:
                browser = pw.chromium.launch(headless=True, chromium_sandbox=True)
                sandbox_active = True
                logger.info(
                    "Chromium sandbox started (mode=unscripted, chromium_sandbox=True, uid=%s)",
                    uid,
                )
            except PlaywrightError as exc:
                if required:
                    raise _sandbox_required_error(uid, str(exc)) from exc
                logger.warning(
                    "Chromium sandbox NOT started (mode=unscripted, uid=%s): %s — "
                    "falling back to chromium_sandbox=False",
                    uid,
                    exc,
                )
                browser = pw.chromium.launch(headless=True, chromium_sandbox=False)
        else:
            logger.warning(
                "Chromium sandbox NOT started (mode=unscripted, uid=%s/root) — "
                "running with chromium_sandbox=False",
                uid,
            )
            browser = pw.chromium.launch(headless=True, chromium_sandbox=False)
    except BaseException as exc:
        logger.error(
            "Chromium browser failed to start (mode=unscripted, uid=%s): %s",
            uid,
            exc,
        )
        _close_browser_entry(entry)
        raise
    entry["browser"] = browser
    entry["sandbox_active"] = sandbox_active
    entry["uses"] = 1
    return browser


def log_chromium_sandbox_status(
    context: str = "startup", *, keep_warm: bool = False
) -> bool:
    """Probe headless Chromium OS sandbox availability and log a clear status line.

    Returns True if Chromium launched with ``chromium_sandbox=True``, False otherwise.
    Raises ``ChromiumSandboxRequiredError`` (so the CLI or worker stops at
    startup) when the sandbox is required and cannot start (SH-2, D-78), and
    ``ChromiumUnavailableError`` when Chromium cannot start at all (SH-3, D-79).
    """
    uid = os.geteuid() if hasattr(os, "geteuid") else "n/a"
    try:
        _get_warm_unscripted_browser()
        entry = _get_tls_entry()
        sandbox_ok = bool(entry.get("sandbox_active"))
        if sandbox_ok:
            logger.info(
                "[%s] ✅ Chromium OS sandbox READY (chromium_sandbox=True, uid=%s)",
                context,
                uid,
            )
        else:
            logger.warning(
                "[%s] ⚠️  Chromium OS sandbox NOT active (chromium_sandbox=False, uid=%s) — "
                "unscripted static HTML will use unsandboxed fallback; scripted SEC pages will fail closed",
                context,
                uid,
            )
        if not keep_warm:
            close_thread_playwright()
        return sandbox_ok
    except ChromiumSandboxRequiredError as exc:
        logger.error("[%s] ❌ %s — aborting", context, exc)
        close_thread_playwright()
        raise
    except Exception as exc:
        # SH-3 (D-79): without a browser no value verifies and every write is
        # withheld, so stop now instead of "running" while writing nothing.
        logger.error(
            "[%s] ❌ Chromium could not start (uid=%s): %s — aborting",
            context,
            uid,
            exc,
        )
        close_thread_playwright()
        raise ChromiumUnavailableError(
            f"headless Chromium could not start (uid={uid}): {exc}"
        ) from exc


_DOM_EVALUATE_JS = """() => {
    for (const el of document.getElementsByTagName('*')) {
        const tn = el.tagName ? el.tagName.toLowerCase() : '';
        if (tn === 'ix:hidden' || tn === 'ix:header' || tn === 'ix:resources') {
            el.style.setProperty('display', 'none', 'important');
        }
    }
    const visible = element => {
        if (typeof element.checkVisibility !== 'function' ||
            !element.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return false;
        for (let node = element; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (style.filter !== 'none' || style.clipPath !== 'none' ||
                style.backgroundImage !== 'none') return false;
        }
        const style = getComputedStyle(element);
        for (const pseudo of ['::before', '::after']) {
            const content = getComputedStyle(element, pseudo).content;
            if (content !== 'none' && content !== 'normal') return false;
        }
        if (style.color === 'rgba(0, 0, 0, 0)' ||
            style.webkitTextFillColor === 'rgba(0, 0, 0, 0)') return false;
        let background = 'rgb(255, 255, 255)';
        for (let node = element; node; node = node.parentElement) {
            const color = getComputedStyle(node).backgroundColor;
            if (color !== 'rgba(0, 0, 0, 0)') {
                background = color;
                break;
            }
        }
        if (style.color === background || style.webkitTextFillColor === background) return false;
        const rect = element.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
    };

    const counts = new Map();
    for (const element of document.querySelectorAll('[id]')) {
        counts.set(element.id, (counts.get(element.id) || 0) + 1);
    }
    const cells = {};
    for (const fact of document.querySelectorAll('[id]')) {
        if (fact.tagName.toLowerCase() !== 'ix:nonfraction') continue;
        const cell = fact.closest('td, th');
        if (!cell || counts.get(fact.id) !== 1) continue;
        const textNodesVisible = [cell, ...cell.querySelectorAll('*')].every(
            element => !element.textContent.trim() || visible(element)
        );
        const siblingsVisible = [cell.previousElementSibling, cell.nextElementSibling]
            .filter(element => element && ['(', ')', '-', '−'].includes(element.textContent.trim()))
            .every(visible);
        const siblingGeneratedContent = [cell.previousElementSibling, cell.nextElementSibling]
            .filter(Boolean)
            .some(element => ['::before', '::after'].some(pseudo => {
                const content = getComputedStyle(element, pseudo).content;
                return content !== 'none' && content !== 'normal';
            }));
        cells[fact.id] = {
            visible: visible(fact) && textNodesVisible && siblingsVisible && !siblingGeneratedContent,
            text: cell.innerText,
            context: fact.getAttribute('contextRef'),
            concept: fact.getAttribute('name'),
            previous: cell.previousElementSibling?.textContent.trim() || '',
            following: cell.nextElementSibling?.textContent.trim() || ''
        };
    }

    const cleanText = s => (s || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();
    const titleKeywords = [
        'consolidated', 'statement', 'balance sheet', 'operations', 'income',
        'cash flow', 'earnings', 'financial position', 'in thousands',
        'in millions', 'in billions', 'unaudited', 'disaggregat', 'segment',
        'revenue', 'net sales', 'cost of'
    ];
    const findTableTitle = tbl => {
        const parts = [];
        const cap = tbl.querySelector('caption');
        if (cap) {
            const ct = cleanText(cap.innerText || cap.textContent);
            if (ct) parts.push(ct.slice(0, 160));
        }
        const headingSelector = 'h1,h2,h3,h4,p,div,b,strong,font';
        const candidates = Array.from(document.querySelectorAll(headingSelector));
        // Binary search / reverse scan preceding elements before tbl
        let checked = 0;
        for (let i = candidates.length - 1; i >= 0 && checked < 16; i--) {
            const el = candidates[i];
            if (!(el.compareDocumentPosition(tbl) & Node.DOCUMENT_POSITION_FOLLOWING)) continue;
            if (el.contains(tbl)) continue;
            checked++;
            if (typeof el.checkVisibility === 'function' &&
                !el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
            const txt = cleanText(el.innerText || el.textContent);
            if (!txt || txt.length > 220) continue;
            const low = txt.toLowerCase();
            if (titleKeywords.some(kw => low.includes(kw))) {
                if (!parts.includes(txt.slice(0, 160))) {
                    parts.unshift(txt.slice(0, 160));
                    if (parts.length >= 2) break;
                }
            }
        }
        return parts.join(' | ');
    };

    const firstCharLeft = cell => {
        const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
        let node;
        while ((node = walker.nextNode())) {
            const val = node.nodeValue || '';
            const m = val.match(/\\S/);
            if (m && m.index !== undefined) {
                const parent = node.parentElement;
                if (parent && typeof parent.checkVisibility === 'function' &&
                    !parent.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
                const range = document.createRange();
                range.setStart(node, m.index);
                range.setEnd(node, Math.min(val.length, m.index + 1));
                const r = range.getBoundingClientRect();
                if (r.width > 0 || r.height > 0) {
                    return { left: r.left, el: parent || cell };
                }
            }
        }
        const r = cell.getBoundingClientRect();
        return { left: r.left, el: cell };
    };

    const isNumericLike = s => /^[\\$€£¥]?\\s*\\(?[-−+]?\\d[\\d,]*(?:\\.\\d+)?%?\\)?$/.test(s);

    const tables = [];
    const allTables = Array.from(document.querySelectorAll('table'));
    for (let domIdx = 0; domIdx < allTables.length; domIdx++) {
        const tbl = allTables[domIdx];
        if (typeof tbl.checkVisibility === 'function' &&
            !tbl.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
        const tRect = tbl.getBoundingClientRect();
        if (tRect.width <= 0 || tRect.height <= 0) continue;

        // Direct rows belonging to this table (ignore nested sub-tables)
        const trs = Array.from(tbl.querySelectorAll('tr')).filter(tr => tr.closest('table') === tbl);
        if (trs.length < 3) continue;

        const grid = [];
        const gridSpans = [];
        const rawRowMeta = [];
        const occupied = [];

        for (let r = 0; r < trs.length; r++) {
            const tr = trs[r];
            if (typeof tr.checkVisibility === 'function' &&
                !tr.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
            const trRect = tr.getBoundingClientRect();
            if (trRect.height <= 0) continue;

            if (!occupied[r]) occupied[r] = [];
            const rowCells = [];
            const rowSpans = [];
            let colCursor = 0;
            let labelMeta = null;
            let topRule = false;
            let doubleBottom = false;

            const trStyle = getComputedStyle(tr);
            if (trStyle.borderTopStyle !== 'none' && parseFloat(trStyle.borderTopWidth) >= 0.5) topRule = true;
            if (trStyle.borderBottomStyle === 'double' ||
                (trStyle.borderBottomStyle !== 'none' && parseFloat(trStyle.borderBottomWidth) >= 2.5)) {
                doubleBottom = true;
            }

            const tds = Array.from(tr.children).filter(
                c => c.tagName === 'TD' || c.tagName === 'TH'
            );
            for (const td of tds) {
                while (occupied[r][colCursor]) {
                    if (rowCells[colCursor] === undefined) rowCells[colCursor] = '';
                    colCursor++;
                }
                const cSpan = Math.max(1, Math.min(td.colSpan || 1, 20));
                const rSpan = Math.max(1, Math.min(td.rowSpan || 1, 20));
                const tdVisible = typeof td.checkVisibility !== 'function' ||
                    td.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
                const txt = tdVisible ? cleanText(td.innerText || td.textContent) : '';

                if (txt && txt !== '$' && !labelMeta) {
                    const pos = firstCharLeft(td);
                    const st = getComputedStyle(pos.el);
                    const fw = st.fontWeight || '';
                    const isBold = fw === 'bold' || fw === 'bolder' || parseInt(fw, 10) >= 600 ||
                        td.tagName === 'TH' || Boolean(td.querySelector('b, strong'));
                    labelMeta = { left: pos.left, bold: isBold };
                }
                if (txt && isNumericLike(txt)) {
                    const tdSt = getComputedStyle(td);
                    if (tdSt.borderTopStyle !== 'none' && parseFloat(tdSt.borderTopWidth) >= 0.5) topRule = true;
                    if (tdSt.borderBottomStyle === 'double' ||
                        (tdSt.borderBottomStyle !== 'none' && parseFloat(tdSt.borderBottomWidth) >= 2.5)) {
                        doubleBottom = true;
                    }
                }

                rowCells[colCursor] = txt === '$' ? '' : txt;
                rowSpans[colCursor] = cSpan;
                for (let cs = 1; cs < cSpan; cs++) {
                    rowCells[colCursor + cs] = '';
                    rowSpans[colCursor + cs] = 1;
                }
                if (rSpan > 1) {
                    for (let rs = 1; rs < rSpan; rs++) {
                        if (!occupied[r + rs]) occupied[r + rs] = [];
                        for (let cs = 0; cs < cSpan; cs++) {
                            occupied[r + rs][colCursor + cs] = true;
                        }
                    }
                }
                colCursor += cSpan;
            }

            // Merge split '(' and ')' or '%' gutter cells onto the adjacent numeric cell
            for (let c = 0; c < rowCells.length; c++) {
                const cur = rowCells[c] || '';
                if (cur === '(' && c + 1 < rowCells.length && rowCells[c + 1] && isNumericLike(rowCells[c + 1])) {
                    rowCells[c + 1] = '(' + rowCells[c + 1];
                    rowCells[c] = '';
                } else if ((cur === ')' || cur === '%)' || cur === '%') && c > 0) {
                    let prevIdx = c - 1;
                    while (prevIdx > 0 && !rowCells[prevIdx]) prevIdx--;
                    if (rowCells[prevIdx] && (rowCells[prevIdx].startsWith('(') || isNumericLike(rowCells[prevIdx]))) {
                        rowCells[prevIdx] = rowCells[prevIdx] + cur;
                        rowCells[c] = '';
                    }
                }
            }

            if (rowCells.some(v => v && v.length > 0)) {
                grid.push(rowCells);
                gridSpans.push(rowSpans);
                rawRowMeta.push({
                    left: labelMeta ? labelMeta.left : null,
                    bold: labelMeta ? labelMeta.bold : false,
                    top_rule: topRule,
                    double_bottom: doubleBottom
                });
            }
        }

        if (grid.length < 3) continue;

        // Align colspan headers (e.g. <th colspan="2">2026</th> spanning a '$'/'(' gutter + value col)
        // onto the populated value sub-column so empty gutter columns collapse cleanly.
        for (let r = 0; r < grid.length; r++) {
            const spans = gridSpans[r] || [];
            for (let c = 0; c < grid[r].length; c++) {
                const span = spans[c] || 1;
                if (span > 1 && grid[r][c]) {
                    const hasUnspannedInC = grid.some(
                        (otherRow, orIdx) => orIdx !== r && ((gridSpans[orIdx] || [])[c] || 1) === 1 && (otherRow[c] || '') !== ''
                    );
                    if (!hasUnspannedInC) {
                        for (let sub = c + 1; sub < c + span; sub++) {
                            const hasDataInSub = grid.some(
                                (otherRow, orIdx) => orIdx !== r && (otherRow[sub] || '') !== ''
                            );
                            if (hasDataInSub && !(grid[r][sub] || '')) {
                                grid[r][sub] = grid[r][c];
                                grid[r][c] = '';
                                break;
                            }
                        }
                    }
                }
            }
        }

        // Keep only columns that contain data in at least one row (drops pure spacer columns
        // while preserving genuinely blank cells in real period columns)
        const maxCols = Math.max(...grid.map(r => r.length));
        const activeCols = [];
        for (let c = 0; c < maxCols; c++) {
            if (grid.some(r => (r[c] || '') !== '')) {
                activeCols.push(c);
            }
        }
        if (!activeCols.length) continue;

        // Baseline label x-coordinate across non-header rows
        const dataLefts = rawRowMeta
            .filter((m, idx) => idx >= 1 && m.left !== null)
            .map(m => m.left);
        const minLeft = dataLefts.length ? Math.min(...dataLefts) : 0;

        const rowIndentPxs = rawRowMeta.map((meta, i) =>
            (meta.left !== null && i >= 1) ? Math.max(0, Math.round(meta.left - minLeft)) : 0
        );
        const positiveIndents = rowIndentPxs.filter(px => px >= 6).sort((a, b) => a - b);
        const tierCenters = [];
        for (const px of positiveIndents) {
            if (!tierCenters.length || px - tierCenters[tierCenters.length - 1] > 5) {
                if (tierCenters.length < 6) tierCenters.push(px);
            }
        }

        const finalRows = [];
        const rowStyles = [];
        for (let i = 0; i < grid.length; i++) {
            let projected = activeCols.map(c => grid[i][c] || '');
            // Trim trailing empty cells on single-cell section header rows
            const nonEmptyCount = projected.filter(Boolean).length;
            if (nonEmptyCount === 1) {
                projected = [projected.find(Boolean)];
            } else {
                while (projected.length > 1 && projected[projected.length - 1] === '') {
                    projected.pop();
                }
            }
            finalRows.push(projected);
            const meta = rawRowMeta[i];
            const indentPx = rowIndentPxs[i];
            let indentLevel = 0;
            if (indentPx >= 6 && tierCenters.length) {
                let bestIdx = 0;
                let bestDist = Math.abs(indentPx - tierCenters[0]);
                for (let t = 1; t < tierCenters.length; t++) {
                    const dist = Math.abs(indentPx - tierCenters[t]);
                    if (dist < bestDist) {
                        bestDist = dist;
                        bestIdx = t;
                    }
                }
                indentLevel = bestIdx + 1;
            }
            rowStyles.push({
                indent_px: indentPx,
                indent_level: indentLevel,
                bold: Boolean(meta.bold),
                top_rule: Boolean(meta.top_rule),
                double_bottom: Boolean(meta.double_bottom)
            });
        }

        tables.push({
            table_id: tables.length,
            dom_index: domIdx,
            title: findTableTitle(tbl),
            row_count: finalRows.length,
            rows: finalRows,
            row_styles: rowStyles
        });
    }

    const rawBodyText = document.body ? (document.body.innerText || '') : '';
    const lines = rawBodyText.split('\\n').map(cleanText).filter(Boolean);

    return { cells, tables, lines };
}"""


def _render_dom_snapshot(
    html: str,
    *,
    script_urls: set[str],
    image_urls: set[str],
    document_url: str,
) -> dict[str, Any]:
    scripted = bool(script_urls)
    cache_key: str | None = None
    if not scripted:
        cache_key = hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()
        with _SNAPSHOT_CACHE_LOCK:
            cached = _SNAPSHOT_CACHE.get(cache_key)
            if cached is not None:
                _SNAPSHOT_CACHE.move_to_end(cache_key)
                return cached

    failures: list[str] = []
    asset_cache: dict[str, tuple[bytes, str]] = {}
    asset_attempts = 0

    def handle_request(route: Any) -> None:
        nonlocal asset_attempts
        request = route.request
        url = request.url
        if (
            request.method == "GET"
            and url == document_url
            and request.resource_type == "document"
        ):
            route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=html,
                headers={
                    "Content-Security-Policy": (
                        "default-src 'none'; script-src https://www.sec.gov https://sec.gov; "
                        "style-src 'unsafe-inline'; img-src https://www.sec.gov https://sec.gov; "
                        "connect-src 'none'; worker-src 'none'; frame-src 'none'; "
                        "object-src 'none'; base-uri 'none'; form-action 'none'"
                    )
                },
            )
            return
        allowed = request.method == "GET" and (
            (request.resource_type == "script" and url in script_urls)
            or (request.resource_type == "image" and url in image_urls)
        )
        parsed = urlsplit(url)
        try:
            port = parsed.port
        except ValueError:
            failures.append("blocked rendering request: invalid port")
            route.abort()
            return
        if (
            not allowed
            or parsed.scheme != "https"
            or parsed.hostname not in {"www.sec.gov", "sec.gov"}
            or parsed.username
            or parsed.password
            or port not in (None, 443)
        ):
            failures.append(
                f"blocked rendering request: {request.resource_type} {request.method} "
                f"to {parsed.hostname or '(no host)'}"
            )
            route.abort()
            return
        try:
            if url not in asset_cache:
                asset_attempts += 1
                if asset_attempts > 32:
                    raise SignVerificationError("too many SEC rendering assets")
                from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter

                _global_rate_limiter.acquire()
                with requests.Session() as session:
                    session.trust_env = False
                    with session.get(
                        url,
                        headers={  # KB-23: SEC_USER_AGENT when set
                            "User-Agent": sec_user_agent_or()
                        },
                        timeout=15,
                        allow_redirects=False,
                        stream=True,
                    ) as response:
                        if response.status_code != 200:
                            raise SignVerificationError(
                                f"SEC asset returned HTTP {response.status_code}"
                            )
                        content_type = response.headers.get("Content-Type", "").lower()
                        if (
                            request.resource_type == "image"
                            and not content_type.startswith("image/")
                        ):
                            raise SignVerificationError(
                                "SEC image has an unsupported content type"
                            )
                        if request.resource_type == "script" and not any(
                            kind in content_type
                            for kind in ("javascript", "ecmascript")
                        ):
                            raise SignVerificationError(
                                "SEC script has an unsupported content type"
                            )
                        chunks: list[bytes] = []
                        size = 0
                        for chunk in response.iter_content(chunk_size=65536):
                            size += len(chunk)
                            if size > 10_000_000:
                                raise SignVerificationError(
                                    "SEC asset exceeds size limit"
                                )
                            chunks.append(chunk)
                        asset_cache[url] = (
                            b"".join(chunks),
                            content_type,
                        )
            body, content_type = asset_cache[url]
            route.fulfill(status=200, content_type=content_type, body=body)
        except (requests.RequestException, SignVerificationError, OSError) as exc:
            failures.append(f"SEC asset unavailable: {exc}")
            route.abort()

    try:
        if scripted:
            playwright = get_thread_playwright()
            uid = os.geteuid() if hasattr(os, "geteuid") else "n/a"
            try:
                browser = playwright.chromium.launch(
                    headless=True, chromium_sandbox=True
                )
                logger.info(
                    "Chromium sandbox started (mode=scripted, chromium_sandbox=True, uid=%s)",
                    uid,
                )
            except PlaywrightError as exc:
                logger.error(
                    "Chromium sandbox NOT started (mode=scripted, chromium_sandbox=True, uid=%s): %s",
                    uid,
                    exc,
                )
                raise
            try:
                context = browser.new_context(
                    java_script_enabled=True, service_workers="block"
                )
                try:
                    context.route("**/*", handle_request)

                    def block_websocket(ws: Any) -> None:
                        failures.append("blocked rendering WebSocket")
                        ws.close()

                    context.route_web_socket("**/*", block_websocket)
                    page = context.new_page()
                    page.expose_binding(
                        "__sec_rendering_violation",
                        lambda _source, directive: failures.append(
                            f"blocked rendering policy: {directive}"
                        ),
                    )
                    page.add_init_script("""(() => {
                        document.addEventListener('securitypolicyviolation', event => {
                            window.__sec_rendering_violation(event.violatedDirective);
                        });
                    })();""")
                    page.on(
                        "pageerror",
                        lambda exc: failures.append(f"rendering script failed: {exc}"),
                    )
                    page.goto(document_url, wait_until="networkidle", timeout=60_000)
                    if failures:
                        raise SignVerificationError("; ".join(failures[:5]))
                    snap = page.evaluate(_DOM_EVALUATE_JS)
                finally:
                    context.close()
            finally:
                browser.close()
        else:
            for attempt in range(2):
                try:
                    browser = _get_warm_unscripted_browser()
                    context = browser.new_context(
                        java_script_enabled=False, service_workers="block"
                    )
                    try:
                        context.route("**/*", lambda route: route.abort())
                        page = context.new_page()
                        page.set_content(
                            html, wait_until="domcontentloaded", timeout=60_000
                        )
                        snap = page.evaluate(_DOM_EVALUATE_JS)
                        break
                    finally:
                        context.close()
                except (PlaywrightError, RuntimeError):
                    entry = getattr(_BROWSER_TLS, "entry", None)
                    if entry is not None:
                        _close_browser_entry(entry)
                    if attempt == 1:
                        raise
    except (PlaywrightError, RuntimeError) as exc:
        raise SignVerificationError(f"SEC HTML rendering failed: {exc}") from exc

    if cache_key is not None:
        with _SNAPSHOT_CACHE_LOCK:
            _SNAPSHOT_CACHE[cache_key] = snap
            _SNAPSHOT_CACHE.move_to_end(cache_key)
            while len(_SNAPSHOT_CACHE) > _SNAPSHOT_CACHE_MAX:
                _SNAPSHOT_CACHE.popitem(last=False)
    return snap


def render_filing_dom_snapshot(html: str) -> dict[str, Any]:
    """Render static SEC filing HTML in headless Chromium and return 2D tables + visible lines.

    Shares the exact LRU snapshot cache and warm browser pool with ``SecHtmlSignVerifier``,
    so calling this in ``html_table_tools`` / ``hierarchy_agent`` / ``revenue_cost_breakdowns``
    incurs zero extra Chromium renders at ``persist`` time.
    """
    cleaned = strip_sec_cdn_telemetry(html or "")
    if not cleaned.strip():
        return {"cells": {}, "tables": [], "lines": []}
    return _render_dom_snapshot(
        cleaned,
        script_urls=set(),
        image_urls=set(),
        document_url="https://www.sec.gov/filing.html",
    )


# D-169: the inline-XBRL standard requires an ``id`` only on a fact something
# points to, so some filers leave most facts without one (PLTR FY2021 Q2: 38
# of 780). Such a fact gets a stable generated id, in document order, so the
# same checks (one fact, visible, its own table cell, same value) can run; the
# item is then matched to it by its concept and context.
_NOID_PREFIX = "gotham-noid-"
_IX_NONFRACTION_TAG = re.compile(r"<(ix:nonfraction)\b([^>]*)>", re.IGNORECASE)
_HAS_ID_ATTR = re.compile(r"\sid\s*=", re.IGNORECASE)


def give_ids_to_unidentified_facts(html: str) -> str:
    """Give each ``ix:nonFraction`` without an ``id`` a stable generated one."""
    counter = 0

    def add_id(match: re.Match) -> str:
        nonlocal counter
        tag, attrs = match.group(1), match.group(2)
        if _HAS_ID_ATTR.search(attrs):
            return match.group(0)
        counter += 1
        return f'<{tag} id="{_NOID_PREFIX}{counter}"{attrs}>'

    return _IX_NONFRACTION_TAG.sub(add_id, html)


@dataclass(frozen=True)
class VerifiedSign:
    value: float
    fact_id: str
    context_id: str
    concept: str
    displayed_text: str


# length of a year-to-date cash flow period in a Q2 / Q3 10-Q
_BALANCE_SUFFIX = re.compile(
    r"(,| at)\s*(the )?(beginning|ending|end)( balances?| of (the )?(period|year))$",
    re.IGNORECASE,
)
_YTD_DAYS = {2: (165, 200), 3: (255, 295)}


def _normalized_label(text: str) -> tuple[str, set[str]]:
    cleaned = re.sub(r"\(\d+\)|\[[a-z0-9]+\]", " ", text.lower())
    tokens = [t for t in re.split(r"[^a-z0-9]+", cleaned) if t]
    sig = {t for t in tokens if len(t) >= 2 and not t.isdigit()}
    return " ".join(tokens), sig


class SecHtmlSignVerifier:
    """Match the selected XBRL fact, not a concept or a neighboring period."""

    def __init__(
        self,
        html: str | None,
        *,
        cik: str | None = None,
        accession_number: str | None = None,
    ):
        if not isinstance(html, str) or not html.strip():
            raise SignVerificationError("SEC HTML is unavailable")
        html = give_ids_to_unidentified_facts(strip_sec_cdn_telemetry(html))
        # SH-1 (D-133): a rendered cell verifies one claim; cell id -> claim
        self._consumed_cells: dict[str, tuple[str, str, str]] = {}
        soup = BeautifulSoup(html, "html.parser")
        scripts = soup.find_all("script")
        if any(
            not script.get("src") or script.get_text(strip=True) for script in scripts
        ) or soup.find(
            lambda tag: any(
                re.fullmatch(r"on[a-z]+", str(attr), re.IGNORECASE)
                for attr in tag.attrs
            )
        ):
            raise SignVerificationError(
                "inline scripts or event handlers cannot be verified"
            )
        cik_digits = str(cik or "").lstrip("0")
        accession = str(accession_number or "").replace("-", "")
        document_url = "https://www.sec.gov/filing.html"
        if cik_digits.isdigit() and accession.isdigit():
            document_url = f"https://www.sec.gov/Archives/edgar/data/{cik_digits}/{accession}/filing.html"
        script_urls = {urljoin(document_url, str(script["src"])) for script in scripts}
        image_urls = {
            urljoin(document_url, str(image["src"]))
            for image in soup.find_all("img", src=True)
        }
        self._hidden_nodes: set[int] = set()
        if soup.find("link", rel=lambda rel: rel and "stylesheet" in rel):
            raise SignVerificationError("external stylesheets cannot be verified")
        for style_node in soup.find_all("style"):
            css = re.sub(r"/\*.*?\*/", "", style_node.get_text(), flags=re.DOTALL)
            if re.search(r"@import\b", css, re.IGNORECASE):
                raise SignVerificationError("imported stylesheets cannot be verified")
            if re.search(r"(?:^|[;{])\s*content\s*:", css, re.IGNORECASE):
                raise SignVerificationError("CSS-generated content cannot be verified")
            for rule in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
                selector, declarations = rule.groups()
                if not _HIDDEN_STYLE.search(declarations):
                    continue
                try:
                    self._hidden_nodes.update(
                        id(node) for node in soup.select(selector.strip())
                    )
                except (SelectorSyntaxError, NotImplementedError) as exc:
                    raise SignVerificationError(
                        "hidden CSS selector cannot be verified"
                    ) from exc
        self._contexts: dict[str, list[Any]] = {}
        for context in soup.find_all(
            lambda tag: tag.name and tag.name.lower() == "xbrli:context"
        ):
            context_id = context.get("id")
            if context_id:
                self._contexts.setdefault(str(context_id), []).append(context)
        self._facts: dict[str, list[Any]] = {}
        # (concept, context) -> ids of the facts reporting it, in document order
        self._fact_ids_by_identity: dict[tuple[str, str], list[str]] = {}
        for fact in soup.find_all(
            lambda tag: tag.name and tag.name.lower() == "ix:nonfraction"
        ):
            fact_id = fact.get("id")
            if fact_id:
                self._facts.setdefault(str(fact_id), []).append(fact)
                fact_tag: Any = fact
                identity = (
                    str(fact_tag.get("name") or ""),
                    str(fact_tag.get("contextref") or ""),
                )
                if all(identity):
                    self._fact_ids_by_identity.setdefault(identity, []).append(
                        str(fact_id)
                    )
        self._dom_tables = soup.find_all("table")
        if self._facts or self._dom_tables:
            snap = _render_dom_snapshot(
                html,
                script_urls=script_urls,
                image_urls=image_urls,
                document_url=document_url,
            )
            self._rendered = snap["cells"]
            self._tables: list[dict[str, Any]] = snap["tables"]
            self._visible_lines: list[str] = snap["lines"]
        else:
            self._rendered = {}
            self._tables = []
            self._visible_lines = []

    def verify(
        self,
        *,
        fact_id: str,
        context_id: str,
        concept: str,
        value: float,
        reporting_period: dict[str, Any] | None = None,
        form_type: str | None = None,
        statement_type: str | None = None,
        dimensions: dict[str, Any] | None = None,
    ) -> VerifiedSign:
        if not fact_id or not context_id or not concept:
            raise SignVerificationError("missing fact, context, or concept identity")
        matches = self._facts.get(str(fact_id), [])
        if len(matches) != 1:
            raise SignVerificationError("fact ID is missing or ambiguous in SEC HTML")
        fact = matches[0]
        if fact.get("contextref") != context_id or fact.get("name") != concept:
            raise SignVerificationError("fact identity does not match SEC HTML")
        if reporting_period is not None:
            self._verify_context(
                context_id, reporting_period, form_type, statement_type, dimensions
            )
        for node in [fact, *fact.parents]:
            if getattr(node, "name", None) is None:
                continue
            style = str(node.get("style") or "")
            if (
                node.has_attr("hidden")
                or node.name.lower() == "ix:hidden"
                or id(node) in self._hidden_nodes
                or _HIDDEN_STYLE.search(style)
            ):
                raise SignVerificationError("fact is hidden in SEC HTML")
        cell = fact.find_parent(["td", "th"])
        if cell is None or cell.find_parent("table") is None:
            raise SignVerificationError("fact is not in an SEC HTML table cell")
        rendered = self._rendered.get(str(fact_id))
        if not rendered or not rendered.get("visible"):
            raise SignVerificationError("fact is not visible in the rendered SEC HTML")
        if rendered.get("context") != context_id or rendered.get("concept") != concept:
            raise SignVerificationError(
                "rendered fact identity does not match SEC HTML"
            )
        if re.sub(r"\s+", "", str(rendered.get("text") or "")) != re.sub(
            r"\s+", "", cell.get_text("", strip=True)
        ):
            raise SignVerificationError("rendered cell text does not match HTML")
        if (
            len(
                cell.find_all(
                    lambda tag: tag.name and tag.name.lower() == "ix:nonfraction"
                )
            )
            != 1
        ):
            raise SignVerificationError("cell contains multiple numeric facts")
        for node in cell.find_all(True):
            if (
                node.has_attr("hidden")
                or id(node) in self._hidden_nodes
                or _HIDDEN_STYLE.search(str(node.get("style") or ""))
            ):
                raise SignVerificationError("cell contains hidden content")

        text = cell.get_text("", strip=True).replace("\xa0", "").strip()
        previous = cell.find_previous_sibling(["td", "th"])
        following = cell.find_next_sibling(["td", "th"])
        if re.sub(r"\s+", "", str(rendered.get("previous") or "")) != re.sub(
            r"\s+", "", previous.get_text("", strip=True) if previous else ""
        ) or re.sub(r"\s+", "", str(rendered.get("following") or "")) != re.sub(
            r"\s+", "", following.get_text("", strip=True) if following else ""
        ):
            raise SignVerificationError(
                "rendered adjacent cell text does not match HTML"
            )
        if any(
            sibling is not None and sibling.get_text("", strip=True) in {"-", "−"}
            for sibling in (previous, following)
        ):
            raise SignVerificationError("standalone adjacent minus sign is ambiguous")
        if previous is not None and previous.get_text("", strip=True) == "(":
            if any(
                node.has_attr("hidden")
                or id(node) in self._hidden_nodes
                or _HIDDEN_STYLE.search(str(node.get("style") or ""))
                for node in [previous, *previous.find_all(True)]
            ):
                raise SignVerificationError(
                    "opening parenthesis visibility is ambiguous"
                )
            text = "(" + text
        if following is not None and following.get_text("", strip=True) == ")":
            if any(
                node.has_attr("hidden")
                or id(node) in self._hidden_nodes
                or _HIDDEN_STYLE.search(str(node.get("style") or ""))
                for node in [following, *following.find_all(True)]
            ):
                raise SignVerificationError(
                    "closing parenthesis visibility is ambiguous"
                )
            text += ")"
        compact = re.sub(r"[\s$€£¥]", "", text)
        parenthesized = compact.startswith("(") and compact.endswith(")")
        if "(" in compact or ")" in compact:
            if not parenthesized or compact.count("(") != 1 or compact.count(")") != 1:
                raise SignVerificationError("incomplete or ambiguous parentheses")
            compact = compact[1:-1]
        negative = parenthesized
        # a dash the filing itself tags as zero (inline XBRL ``fixed-zero``)
        zero_format = str(fact.get("format") or "").split(":")[-1]
        if zero_format in {"fixed-zero", "zerodash"} and compact in {"—", "–", "-"}:
            compact = "0"
        if compact.startswith(("-", "−")):
            if negative:
                raise SignVerificationError("ambiguous negative notation")
            negative = True
            compact = compact[1:]
        elif compact.startswith("+"):
            compact = compact[1:]
        if not re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?", compact):
            raise SignVerificationError("cell is not a single supported numeric value")
        compact = compact.removesuffix("%").replace(",", "")
        try:
            scale = int(fact.get("scale", 0))
            if not -20 <= scale <= 20:
                raise SignVerificationError("unsupported inline-XBRL scale")
            displayed = Decimal(compact) * (Decimal(10) ** scale)
            supplied = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise SignVerificationError(
                "invalid numeric value or inline-XBRL scale"
            ) from exc
        if not supplied.is_finite() or abs(supplied) != displayed:
            raise SignVerificationError("cell magnitude differs from extracted value")
        signed = -abs(float(value)) if negative else abs(float(value))
        return VerifiedSign(signed, str(fact_id), str(context_id), str(concept), text)

    def has_fact_for(self, concept: str, context_id: str) -> bool:
        """True when the HTML has an inline fact with this concept and context."""
        return bool(self._fact_ids_by_identity.get((str(concept), str(context_id))))

    def verify_by_identity(
        self,
        *,
        context_id: str,
        concept: str,
        value: float,
        reporting_period: dict[str, Any] | None = None,
        form_type: str | None = None,
        statement_type: str | None = None,
        dimensions: dict[str, Any] | None = None,
    ) -> VerifiedSign:
        """Verify an item that has no fact id by its concept and context (D-169).

        A filing may report one fact in several places (the statement and a
        note). Each candidate goes through every check ``verify`` makes; the
        item is verified when at least one passes and all that pass agree on
        the signed value.
        """
        candidates = self._fact_ids_by_identity.get((str(concept), str(context_id)))
        if not candidates:
            raise SignVerificationError(
                "no inline-XBRL fact with this concept and context in SEC HTML"
            )
        passed: list[VerifiedSign] = []
        first_error: SignVerificationError | None = None
        for fact_id in candidates:
            try:
                passed.append(
                    self.verify(
                        fact_id=fact_id,
                        context_id=context_id,
                        concept=concept,
                        value=value,
                        reporting_period=reporting_period,
                        form_type=form_type,
                        statement_type=statement_type,
                        dimensions=dimensions,
                    )
                )
            except SignVerificationError as exc:
                first_error = first_error or exc
        if not passed:
            assert first_error is not None
            raise first_error
        if len({sign.value for sign in passed}) != 1:
            raise SignVerificationError(
                "facts with this concept and context show different signs"
            )
        return passed[0]

    def is_instant(self, context_id: str) -> bool:
        """True when the context is a single date rather than a duration."""
        return any(
            c.find("xbrli:instant") is not None
            for c in self._contexts.get(context_id, [])
        )

    def is_year_to_date(self, context_id: str) -> bool:
        """True when the context's duration is longer than one quarter."""
        for context in self._contexts.get(context_id, []):
            start = context.find("xbrli:startdate")
            end = context.find("xbrli:enddate")
            if start is not None and end is not None:
                days = date.fromisoformat(
                    end.get_text(strip=True)[:10]
                ) - date.fromisoformat(start.get_text(strip=True)[:10])
                return days.days > 116
        return False

    def _verify_context(
        self,
        context_id: str,
        period: dict[str, Any],
        form_type: str | None,
        statement_type: str | None,
        dimensions: dict[str, Any] | None,
    ) -> None:
        contexts = self._contexts.get(context_id, [])
        if len(contexts) != 1:
            raise SignVerificationError(
                "context ID is missing or ambiguous in SEC HTML"
            )
        context = contexts[0]
        period_node = context.find("xbrli:period")
        if period_node is None:
            raise SignVerificationError("context period is missing")

        def parse_date(value: Any) -> date:
            try:
                if isinstance(value, datetime):
                    return value.date()
                if isinstance(value, date):
                    return value
                return date.fromisoformat(str(value)[:10])
            except (TypeError, ValueError) as exc:
                raise SignVerificationError(
                    "invalid or missing context period date"
                ) from exc

        instant = period_node.find("xbrli:instant")
        end = period_node.find("xbrli:enddate")
        start = period_node.find("xbrli:startdate")
        if (instant is None) == (end is None):
            raise SignVerificationError("context period is ambiguous")
        context_end = parse_date((instant or end).get_text(strip=True))
        target_end = parse_date(period.get("period_date") or period.get("end_date"))
        if context_end != target_end:
            raise SignVerificationError("context period does not match target period")
        if instant is None:
            if statement_type == "balancesheet":
                raise SignVerificationError(
                    "duration context does not match an instant statement"
                )
            if start is None:
                raise SignVerificationError("context duration start is missing")
            context_start = parse_date(start.get_text(strip=True))
            if period.get("start_date") and context_start != parse_date(
                period["start_date"]
            ):
                raise SignVerificationError(
                    "context start date does not match target period"
                )
            days = (context_end - context_start).days
            form = str(form_type or "").upper()
            if form in ANNUAL_REPORT_FORMS and not 340 <= days <= 380:
                raise SignVerificationError("context is not an annual duration")
            if form in {"10-Q", "10-Q/A"} and not 75 <= days <= 116:
                low, high = _YTD_DAYS.get(period.get("ytd_quarter") or 0, (1, 0))
                if not low <= days <= high:
                    raise SignVerificationError("context is not a quarterly duration")
        elif statement_type == "income":
            raise SignVerificationError(
                "instant context does not match a duration statement"
            )

        def qname(value: Any) -> tuple[str, str]:
            name = str(value).strip()
            if ":" not in name:
                raise SignVerificationError("dimension QName has no namespace prefix")
            prefix, local = name.split(":", 1)
            for node in [context, *context.parents]:
                namespace = (
                    node.get(f"xmlns:{prefix.lower()}")
                    if getattr(node, "name", None)
                    else None
                )
                if namespace and local:
                    return str(namespace), local
            raise SignVerificationError("dimension QName namespace is unavailable")

        actual_dimensions: dict[tuple[str, str], tuple[str, str]] = {}
        for member in context.find_all("xbrldi:explicitmember"):
            axis = qname(member.get("dimension") or "")
            value = qname(member.get_text(strip=True))
            if axis in actual_dimensions:
                raise SignVerificationError("ambiguous context dimensions")
            actual_dimensions[axis] = value
        if context.find("xbrldi:typedmember"):
            raise SignVerificationError("typed dimensions are not yet verifiable")
        expected = {
            qname(axis): qname(member) for axis, member in (dimensions or {}).items()
        }
        if len(expected) != len(dimensions or {}):
            raise SignVerificationError("ambiguous target dimensions")
        if actual_dimensions != expected:
            raise SignVerificationError(
                "context dimensions do not match target dimensions"
            )

    def verify_unique(
        self,
        *,
        concept: str,
        value: float,
        reporting_period: dict[str, Any],
        form_type: str,
        statement_type: str,
        dimensions: dict[str, Any],
    ) -> VerifiedSign:
        if not concept:
            raise SignVerificationError("missing source concept identity")
        matches: list[VerifiedSign] = []
        for facts in self._facts.values():
            for fact in facts:
                if fact.get("name") != concept:
                    continue
                try:
                    matches.append(
                        self.verify(
                            fact_id=str(fact.get("id") or ""),
                            context_id=str(fact.get("contextref") or ""),
                            concept=concept,
                            value=value,
                            reporting_period=reporting_period,
                            form_type=form_type,
                            statement_type=statement_type,
                            dimensions=dimensions,
                        )
                    )
                except SignVerificationError:
                    continue
        if len(matches) != 1:
            raise SignVerificationError(
                "no unique SEC HTML cell matches the value and context"
            )
        return matches[0]

    def _matching_cells(
        self,
        *,
        label: str,
        value: float,
        unit: str = "USD",
        reporting_period: dict[str, Any] | None = None,
        table_id: int | None = None,
    ) -> list[tuple[bool, str, str, float, str]]:
        """Visible cells that print ``value`` in a row named ``label`` and a column of the
        period's year: (exact label, cell id, table, signed value, text)."""
        if not label or not str(label).strip():
            raise SignVerificationError(
                "missing label for HTML table cell verification"
            )
        try:
            supplied = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise SignVerificationError(
                "invalid numeric value for HTML table cell"
            ) from exc
        if not supplied.is_finite():
            raise SignVerificationError("non-finite numeric value for HTML table cell")

        target_norm, target_tokens = _normalized_label(str(label))
        if not target_norm:
            raise SignVerificationError("empty normalized label for HTML table cell")

        target_years: set[str] = set()
        if isinstance(reporting_period, dict):
            for k in ("period_date", "end_date"):
                raw_d = str(reporting_period.get(k) or "")[:4]
                if len(raw_d) == 4 and raw_d.isdigit():
                    target_years.add(raw_d)
            fy = reporting_period.get("fiscal_year")
            if fy is not None and str(fy).isdigit():
                target_years.add(str(fy))

        if not target_years:
            raise SignVerificationError(
                "no reporting period to map an HTML table column to"
            )

        doc_blob = " ".join(self._visible_lines[:160]).lower()
        is_per_share = str(unit or "").lower() in {
            "usd/shares",
            "per_share",
            "shares_per",
        }

        candidates = (
            [t for t in self._tables if t.get("table_id") == table_id]
            if table_id is not None
            else self._tables
        )

        found: list[tuple[bool, str, str, float, str]] = []
        for tbl in candidates:
            dom_idx = tbl.get("dom_index")
            if isinstance(dom_idx, int) and 0 <= dom_idx < len(self._dom_tables):
                dom_tbl = self._dom_tables[dom_idx]
                if any(
                    getattr(n, "name", None)
                    and (
                        n.has_attr("hidden")
                        or id(n) in self._hidden_nodes
                        or _HIDDEN_STYLE.search(str(n.get("style") or ""))
                    )
                    for n in [dom_tbl, *dom_tbl.parents]
                ):
                    continue

            rows = tbl.get("rows") or []
            if not rows:
                continue

            hdr_text = (
                str(tbl.get("title") or "")
                + " "
                + " ".join(" ".join(r) for r in rows[:3])
            ).lower()
            # The declared scale only; undeclared means as written (no guess).
            if is_per_share:
                sc = Decimal("1")
            elif "in billions" in hdr_text:
                sc = Decimal("1000000000")
            elif "in millions" in hdr_text:
                sc = Decimal("1000000")
            elif "in thousands" in hdr_text:
                sc = Decimal("1000")
            elif "in millions" in doc_blob and "in thousands" not in doc_blob:
                sc = Decimal("1000000")
            elif "in thousands" in doc_blob and "in millions" not in doc_blob:
                sc = Decimal("1000")
            else:
                sc = Decimal("1")

            header_rows = rows[: min(3, len(rows))]

            for r_idx, row in enumerate(rows):
                if len(row) < 2:
                    continue
                row_lbl = str(row[0] or "").strip()
                if not row_lbl:
                    continue
                row_norm, row_tokens = _normalized_label(row_lbl)
                if not row_norm:
                    continue
                label_matches = row_norm == target_norm or (
                    bool(target_tokens)
                    and target_tokens <= row_tokens
                    and len(row_tokens) <= len(target_tokens) + 2
                )
                if not label_matches:
                    continue

                for c_idx in range(1, len(row)):
                    raw_cell = str(row[c_idx] or "").strip()
                    if not raw_cell:
                        continue
                    # Column-year guard: reject columns explicitly labeled for a different year
                    # Column <-> period: the header must name the period's year.
                    col_hdr = " ".join(
                        str(hr[c_idx])
                        for hr in header_rows
                        if c_idx < len(hr) and hr[c_idx]
                    )
                    col_years = set(re.findall(r"\b((?:19|20)\d{2})\b", col_hdr))
                    if not (col_years & target_years):
                        continue

                    compact = re.sub(r"[\s$€£¥]", "", raw_cell)
                    parenthesized = compact.startswith("(") and compact.endswith(")")
                    if "(" in compact or ")" in compact:
                        if (
                            not parenthesized
                            or compact.count("(") != 1
                            or compact.count(")") != 1
                        ):
                            continue
                        compact = compact[1:-1]
                    negative = parenthesized
                    if compact.startswith(("-", "−")):
                        if negative:
                            continue
                        negative = True
                        compact = compact[1:]
                    elif compact.startswith("+"):
                        compact = compact[1:]
                    if not re.fullmatch(
                        r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?", compact
                    ):
                        continue
                    num_str = compact.removesuffix("%").replace(",", "")
                    try:
                        base_dec = Decimal(num_str)
                    except InvalidOperation:
                        continue

                    displayed = base_dec * sc
                    # Exact match (or within half a displayed unit when the
                    # cell shows decimals, i.e. was rounded)
                    exact = abs(supplied) == displayed
                    if not exact and "." in num_str and abs(supplied) > 0:
                        exact = abs(abs(supplied) - displayed) <= Decimal("0.005") * sc
                    if not exact:
                        continue
                    found.append(
                        (
                            row_norm == target_norm,
                            f"html-cell:{tbl.get('table_id', 0)}:{r_idx}:{c_idx}",
                            f"table:{tbl.get('table_id', 0)}",
                            -abs(float(value)) if negative else abs(float(value)),
                            raw_cell,
                        )
                    )

        return found

    def statement_tables(
        self, items: Iterable[dict[str, Any]], reporting_period: dict[str, Any] | None
    ) -> list[int]:
        """The tables of a page without inline tags that print this statement: the one
        with most of its figures, and one next to it where the statement goes on."""
        if self._facts:
            return []
        hits: dict[int, int] = {}
        for item in items:
            label = item.get("original_label") or item.get("label")
            if not label or not item.get("value") or item.get("calculated"):
                continue
            try:
                found = self._matching_cells(
                    label=str(label),
                    value=item["value"],
                    unit=str(item.get("unit") or item.get("unit_id") or "USD"),
                    reporting_period=reporting_period,
                )
            except SignVerificationError:
                continue
            for table in {int(f[2].split(":")[1]) for f in found}:
                hits[table] = hits.get(table, 0) + 1
        if not hits:
            return []
        most = max(hits, key=lambda table: (hits[table], -table))
        if hits[most] < 4:
            return []
        return [
            t for t in (most, most - 1, most + 1) if t == most or hits.get(t, 0) > 3
        ]

    def printed_sign(
        self,
        *,
        label: str,
        value: float,
        unit: str = "USD",
        reporting_period: dict[str, Any] | None = None,
        tables: Collection[int] = (),
    ) -> int | None:
        """1 or -1: how a page without inline tags prints a figure of its XBRL (D-318).

        The figure itself is known, only its sign is asked. ``tables`` are those of its
        statement. No other table is asked: a note can deduct what the statement adds.
        """
        if self._facts or not value or not tables:
            return None
        try:
            found = self._matching_cells(
                label=label, value=value, unit=unit, reporting_period=reporting_period
            )
        except SignVerificationError:
            return None
        own = {f"table:{table}" for table in tables}
        found = [f for f in found if f[2] in own]
        signs = {f[3] > 0 for f in found if f[0]} or {f[3] > 0 for f in found}
        if len(signs) != 1:
            return None
        return 1 if signs.pop() else -1

    def verify_rendered_table_cell(
        self,
        *,
        label: str,
        value: float,
        concept: str = "",
        unit: str = "USD",
        reporting_period: dict[str, Any] | None = None,
        table_id: int | None = None,
    ) -> VerifiedSign:
        """Verify a value with no iXBRL fact id against one visible rendered cell.

        SH-1 (D3, D-133). Verified only when exactly one visible cell matches
        (an exact label beats a fuzzy one), the cell's column header names a
        year of *reporting_period*, the value equals the cell at the scale the
        table or document declares (no guessing), and no other claim already
        used the cell. The sign is the one the cell shows.
        """
        found = self._matching_cells(
            label=label,
            value=value,
            unit=unit,
            reporting_period=reporting_period,
            table_id=table_id,
        )
        claim = (
            str(concept or ""),
            _normalized_label(str(label))[0],
            str(Decimal(str(value))),
        )
        found = [
            f for f in found if self._consumed_cells.get(f[1], claim) == claim
        ] or found
        exact_label = [f for f in found if f[0]]
        found = exact_label or found
        if not found:
            raise SignVerificationError(
                "HTML-recovered value has no matching visible rendered table cell"
            )
        if len({f[1] for f in found}) != 1:
            raise SignVerificationError(
                "no unique visible rendered table cell matches the value"
            )
        _, cell_id, table_ref, signed, raw_cell = found[0]
        if self._consumed_cells.get(cell_id, claim) != claim:
            raise SignVerificationError(
                "the rendered table cell already verified another value"
            )
        self._consumed_cells[cell_id] = claim
        return VerifiedSign(signed, cell_id, table_ref, str(concept or label), raw_cell)


_DERIVED_IDENTITY_OPERANDS: dict[str, tuple[tuple[str, ...], tuple[str, ...], str]] = {
    "Liabilities": (
        ("LiabilitiesAndStockholdersEquity", "EquityAndLiabilities"),
        (
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            "StockholdersEquity",
            "Equity",
        ),
        "sub",
    ),
    "AssetsNoncurrent": (("Assets",), ("AssetsCurrent", "CurrentAssets"), "sub"),
    "NoncurrentAssets": (("Assets",), ("AssetsCurrent", "CurrentAssets"), "sub"),
    "LiabilitiesNoncurrent": (
        ("Liabilities", "TotalLiabilities"),
        ("LiabilitiesCurrent", "CurrentLiabilities"),
        "sub",
    ),
    "NoncurrentLiabilities": (
        ("Liabilities", "TotalLiabilities"),
        ("LiabilitiesCurrent", "CurrentLiabilities"),
        "sub",
    ),
    "GrossProfit": (
        GROSS_PROFIT_REVENUE_LOCALS,
        GROSS_PROFIT_COST_LOCALS,
        "sub_abs_rhs",
    ),
}


def _verify_derived_item_from_operands(
    item: dict[str, Any],
    concept: str,
    verified_by_local: dict[str, tuple[str, float]],
) -> bool:
    """Verify a synthetic ``calculated=True`` subtotal strictly from verified SEC HTML operands."""
    value = item.get("value")
    if value is None or isinstance(value, bool):
        return False
    local = concept.split(":")[-1]
    spec = _DERIVED_IDENTITY_OPERANDS.get(local)
    if not spec:
        return False
    lhs_locals, rhs_locals, mode = spec
    lhs = next(
        (verified_by_local[k] for k in lhs_locals if k in verified_by_local), None
    )
    rhs = next(
        (verified_by_local[k] for k in rhs_locals if k in verified_by_local), None
    )
    if lhs is None or rhs is None:
        return False
    lhs_concept, lhs_val = lhs
    rhs_concept, rhs_val = rhs
    expected = lhs_val - abs(rhs_val) if mode == "sub_abs_rhs" else lhs_val - rhs_val
    supplied = float(value)
    tol = max(abs(expected) * 1e-6, 1.0)
    if abs(supplied - expected) > tol:
        return False
    rounded = round(expected, 6)
    item["value"] = rounded
    item["sec_html_sign"] = {
        "fact_id": f"derived:{concept}",
        "context_id": "derived_from_verified_operands",
        "concept": concept,
        "displayed_text": f"{lhs_concept} - {rhs_concept}",
        "derived_from": [lhs_concept, rhs_concept],
    }
    verified_by_local[local] = (concept, rounded)
    return True


class UnavailableHtmlVerifier:
    """Stands in when the filing HTML cannot be checked at all (D-170).

    Every check fails with *reason*, so every value is
    saved with its XBRL sign.
    """

    def __init__(self, reason: str):
        self.reason = reason or "SEC HTML is unavailable"

    def _fail(self, *args: Any, **kwargs: Any) -> VerifiedSign:
        raise SignVerificationError(self.reason)

    verify = verify_by_identity = verify_rendered_table_cell = _fail

    def has_fact_for(self, concept: str, context_id: str) -> bool:
        return False

    def is_instant(self, context_id: str) -> bool:
        return False

    def is_year_to_date(self, context_id: str) -> bool:
        return False


def _printed_sign(
    item: dict[str, Any],
    verifier: Any,
    period: dict[str, Any] | None,
    tables: Collection[int],
    alike: Collection[tuple[str, float]] = (),
) -> int | None:
    ask = getattr(verifier, "printed_sign", None)
    if not callable(ask) or item.get("calculated"):
        return None
    for name in ("original_label", "fact_label", "label"):
        if item.get(name):
            if _printed_as(item, name) in alike:
                return None
            sign = ask(
                label=str(item[name]),
                value=item["value"],
                unit=str(item.get("unit") or item.get("unit_id") or "USD"),
                reporting_period=period,
                tables=tables,
            )
            if sign in (1, -1):
                return sign
    return None


def _printed_as(item: dict[str, Any], name: str = "") -> tuple[str, float]:
    """What a line and its figure look like on a page: label and amount."""
    names = (name,) if name else ("original_label", "fact_label", "label")
    label = next((str(item[n]) for n in names if item.get(n)), "")
    value = item.get("value")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        value = 0.0
    return _normalized_label(label)[0], abs(float(value))


def _alike(bundle: Any) -> set[tuple[str, float]]:
    """Labels and amounts that two lines of one column have in common (D-332).

    "Other" is a line of the operating and of the investing activities. When both are 5,
    or one is printed under another name, the page cannot say which sign is whose.
    """
    columns = [getattr(bundle, "concepts", None)] + [
        period.get("concepts")
        for period in getattr(bundle, "comparative_periods", None) or []
        if isinstance(period, dict)
    ]
    found: set[tuple[str, float]] = set()
    for column in columns:
        seen: dict[tuple[str, float], Any] = {}
        for item in column or []:
            if not isinstance(item, dict) or not item.get("value"):
                continue
            key, concept = _printed_as(item), item.get("concept")
            if key[0] and seen.setdefault(key, concept) != concept:
                found.add(key)
    return found


def _note_unmatched(
    item: dict[str, Any],
    verifier: Any,
    statement_type: Any,
    period: dict[str, Any] | None = None,
    tables: Collection[int] = (),
    alike: Collection[tuple[str, float]] = (),
) -> None:
    """A value with no tagged filing cell: set its sign and period facts (D-224).

    A page without inline tags still prints the figure, with its sign (D-318). A figure
    that is not found there takes the sign the XBRL presentation gives it: a negated
    label (``negatedLabel`` and the like) is shown with the opposite sign.
    """
    previous = item.get("sign_info")
    info: dict[str, Any] = {}
    role = str(item.get("preferred_label_role") or "")
    value = item.get("value")
    number = (
        value
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else None
    )
    if isinstance(previous, dict) and previous.get("sign_from"):
        # checked again at write time: the sign was already set
        for name in ("sign_from", "reversed"):
            if name in previous:
                info[name] = previous[name]
    elif number and (printed := _printed_sign(item, verifier, period, tables, alike)):
        info["sign_from"] = "filing_page"
        info["reversed"] = number * printed < 0
        item["value"] = abs(number) * printed
    elif "negated" in role.lower() and number is not None:
        item["value"] = -number
        info["sign_from"] = "xbrl_negated_label"
    else:
        info["sign_from"] = "xbrl"
    context_id = item.get("context_id")
    if context_id and statement_type == "cashflow":
        try:
            if verifier.is_instant(str(context_id)):
                info["instant"] = True
            if verifier.is_year_to_date(str(context_id)):
                info["ytd"] = True
        except Exception:  # noqa: BLE001 - period flags are best effort
            pass
    if statement_type == "cashflow" and _is_balance_item(item):
        # a page without inline tags does not say it; the XBRL fact does (D-219)
        info["instant"] = True
    item["sign_info"] = info


def _is_balance_item(item: dict[str, Any]) -> bool:
    """The XBRL fact is a balance on a date, not an amount for a period."""
    period_type = item.get("period_type")
    if period_type in ("instant", "duration"):
        return period_type == "instant"
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}( 00:00:00)?", str(item.get("period"))))


def _target_dimensions(item: dict[str, Any]) -> dict[str, Any]:
    """The axis -> member pairs an item's context must carry."""
    dimensions = (
        item.get("dimensions") if isinstance(item.get("dimensions"), dict) else {}
    )
    details = item.get("dimension_details")
    if dimensions and isinstance(details, dict) and details:
        if set(dimensions) != set(details):
            raise SignVerificationError(
                "dimension details do not match target dimensions"
            )
        dimensions = {
            info.get("axis_qname") or axis: info.get("member_qname")
            or info.get("typed_value")
            or dimensions.get(axis)
            for axis, info in details.items()
            if isinstance(info, dict)
        }
    return dict(dimensions) if isinstance(dimensions, dict) else {}


def verify_statement_bundle(bundle: Any, verifier: Any) -> dict[str, Any]:
    """Correct each value's sign from its filing cell (D-224).

    Every value is kept. One that matches no cell takes the XBRL sign.
    """
    unmatched: list[dict[str, str]] = []
    unmatched_values: dict[str, float] = {}
    statement_type = getattr(bundle, "statement_type", None)
    own_tables: list[int] = []
    alike = _alike(bundle)
    if callable(getattr(verifier, "statement_tables", None)):
        items = getattr(bundle, "concepts", None) or []
        own_tables = verifier.statement_tables(
            [item for item in items if isinstance(item, dict)],
            getattr(bundle, "reporting_period", None),
        )

    def not_matched(
        item: dict[str, Any],
        concept: str,
        reason: str,
        period: dict[str, Any] | None = None,
    ) -> bool:
        """Keep a value with no matching cell; False only when it has no value."""
        if item.get("value") is None:
            return False
        _note_unmatched(item, verifier, statement_type, period, own_tables, alike)
        unmatched.append({"concept": concept, "reason": reason})
        if item.get("fact_id"):
            unmatched_values[str(item["fact_id"])] = item["value"]
        return True

    verified_values: dict[str, float] = {}
    verified_primary_by_local: dict[str, tuple[str, float]] = {}

    def verify_item(
        item: dict[str, Any],
        concept: str,
        period: dict[str, Any],
        form_type: str | None,
    ) -> bool:
        value = item.get("value")
        if value is None:
            return False
        try:
            if item.get("calculated") or isinstance(value, bool):
                raise SignVerificationError(
                    "calculated or non-numeric value has no source cell"
                )
            item_concept = (
                item.get("source_concept") or item.get("concept_name") or concept
            )
            has_identity = getattr(verifier, "has_fact_for", None)
            if (
                not item.get("fact_id")
                and item.get("context_id")
                and callable(has_identity)
                and has_identity(item_concept, item["context_id"])
            ):
                # D-169: an inline fact without an id is found by concept and
                # context, then passes the same checks as one found by id.
                match = verifier.verify_by_identity(
                    context_id=str(item["context_id"]),
                    concept=str(item_concept),
                    value=value,
                    reporting_period=period,
                    form_type=form_type,
                    statement_type=getattr(bundle, "statement_type", None),
                    dimensions=_target_dimensions(item),
                )
            elif not item.get("fact_id"):
                # SH-1 (D-133): no iXBRL fact id -> the strict rendered-cell
                # path, whatever the item's self-declared ``source`` says.
                lbl = (
                    item.get("label")
                    or item.get("fact_label")
                    or next(
                        (
                            d.get("member_label")
                            for d in (item.get("dimension_details") or {}).values()
                            if isinstance(d, dict) and d.get("member_label")
                        ),
                        "",
                    )
                )
                raw_tid = item.get("table_id")
                match = verifier.verify_rendered_table_cell(
                    label=str(lbl or ""),
                    value=value,
                    concept=item.get("source_concept")
                    or item.get("concept_name")
                    or concept,
                    unit=str(item.get("unit") or item.get("unit_id") or "USD"),
                    reporting_period=period,
                    table_id=int(raw_tid) if isinstance(raw_tid, int) else None,
                )
            else:
                dimensions = _target_dimensions(item)
                match = verifier.verify(
                    fact_id=item.get("fact_id") or "",
                    context_id=item.get("context_id") or "",
                    concept=item.get("source_concept")
                    or item.get("concept_name")
                    or concept,
                    value=value,
                    reporting_period=period,
                    form_type=form_type,
                    statement_type=getattr(bundle, "statement_type", None),
                    dimensions=dimensions,
                )
        except SignVerificationError as exc:
            return not_matched(item, concept, str(exc), period)
        # D-218: does the filing print the figure with the opposite of its XBRL sign
        # (a provision in brackets)? Checked again at write time the item already
        # carries the printed sign, so the first answer stands.
        seen = item.get("sec_html_sign")
        if isinstance(seen, dict) and "reversed" in seen:
            is_reversed: bool | None = seen["reversed"]
        else:
            is_reversed = value * match.value < 0 if value else None
        item.pop("sign_info", None)
        item["value"] = match.value
        sign: dict[str, Any] = {
            "fact_id": match.fact_id,
            "context_id": match.context_id,
            "concept": match.concept,
            "displayed_text": match.displayed_text,
        }
        if is_reversed is not None:
            sign["reversed"] = is_reversed
        if match.fact_id.startswith(_NOID_PREFIX):
            # the filing gave this fact no id; record how it was found
            sign["matched_by"] = "concept_context"
        item["sec_html_sign"] = sign
        if getattr(bundle, "statement_type", None) == "cashflow":
            instant = getattr(verifier, "is_instant", None)
            if instant and instant(match.context_id):
                sign["instant"] = True
                # the filing lists the tag twice and may name either row first
                if item.get("label"):
                    item["label"] = _BALANCE_SUFFIX.sub("", item["label"])
            year_to_date = getattr(verifier, "is_year_to_date", None)
            if year_to_date and year_to_date(match.context_id):
                sign["ytd"] = True
        verified_values[match.fact_id] = match.value
        return True

    primary_period = getattr(bundle, "reporting_period", None) or {}
    primary_form = getattr(bundle, "form_type", None)
    ytd_quarter = cumulative_cashflow_quarter(
        getattr(bundle, "statement_type", None), primary_form, primary_period
    )
    if ytd_quarter:
        # this period only: comparative periods keep the quarterly rule
        primary_period = {**primary_period, "ytd_quarter": ytd_quarter}
    deferred_calculated: list[tuple[dict[str, Any], str]] = []
    for item in getattr(bundle, "concepts", None) or []:
        if not isinstance(item, dict):
            continue
        concept = str(item.get("concept") or "")
        if item.get("value") is not None:
            if item.get("calculated") and not isinstance(item.get("value"), bool):
                deferred_calculated.append((item, concept))
            elif verify_item(item, concept, primary_period, primary_form):
                if "sign_info" not in item:
                    verified_primary_by_local.setdefault(
                        concept.split(":")[-1], (concept, float(item["value"]))
                    )
            else:
                item["value"] = None
        facts = item.get("dimensional_facts")
        if isinstance(facts, list):
            item["dimensional_facts"] = [
                fact
                for fact in facts
                if isinstance(fact, dict)
                and (
                    fact.get("value") is None
                    or verify_item(fact, concept, primary_period, primary_form)
                )
            ]

    # Second pass: verify synthetic calculated subtotals strictly from verified SEC HTML operands
    # (evaluate Liabilities before LiabilitiesNoncurrent).
    deferred_calculated.sort(
        key=lambda pair: 0 if pair[1].split(":")[-1] == "Liabilities" else 1
    )
    for item, concept in deferred_calculated:
        if _verify_derived_item_from_operands(item, concept, verified_primary_by_local):
            verified_values[f"derived:{concept}"] = float(item["value"])
        elif not not_matched(
            item, concept, "calculated or non-numeric value has no source cell"
        ):
            item["value"] = None

    for period in getattr(bundle, "comparative_periods", None) or []:
        if not isinstance(period, dict):
            continue
        for key in ("concepts", "dimensional_facts"):
            accepted = []
            comp_verified_by_local: dict[str, tuple[str, float]] = {}
            comp_deferred_calc: list[tuple[dict[str, Any], str]] = []
            for entry in period.get(key) or []:
                if not isinstance(entry, dict):
                    continue
                fact = entry if key == "concepts" else entry.get("dimension_data")
                if not isinstance(fact, dict) or fact.get("value") is None:
                    continue
                concept = str(entry.get("concept") or entry.get("parent_concept") or "")
                if period.get("period_kind") in ("ytd_6m", "ytd_9m"):
                    if not_matched(
                        fact, concept, "derived quarterly value has no source cell"
                    ):
                        accepted.append(entry)
                elif (
                    key == "concepts"
                    and fact.get("calculated")
                    and not isinstance(fact.get("value"), bool)
                ):
                    comp_deferred_calc.append((entry, concept))
                elif verify_item(
                    fact,
                    concept,
                    period.get("reporting_period") or {},
                    period.get("target_form_type"),
                ):
                    if key == "concepts" and "sign_info" not in fact:
                        comp_verified_by_local.setdefault(
                            concept.split(":")[-1], (concept, float(fact["value"]))
                        )
                    accepted.append(entry)
            if comp_deferred_calc:
                comp_deferred_calc.sort(
                    key=lambda pair: 0 if pair[1].split(":")[-1] == "Liabilities" else 1
                )
                for entry, concept in comp_deferred_calc:
                    if _verify_derived_item_from_operands(
                        entry, concept, comp_verified_by_local
                    ):
                        accepted.append(entry)
                    elif not_matched(
                        entry,
                        concept,
                        "calculated or non-numeric value has no source cell",
                    ):
                        accepted.append(entry)
            period[key] = accepted

    values = getattr(bundle, "values", None)
    if isinstance(values, list):
        filtered = []
        for item in values:
            if not isinstance(item, dict):
                continue
            fact_id = item.get("fact_id")
            if fact_id in verified_values:
                item["value"] = verified_values[fact_id]
                filtered.append(item)
            else:
                if fact_id in unmatched_values:
                    item["value"] = unmatched_values[fact_id]
                filtered.append(item)
        bundle.values = filtered
    return {"verified": len(verified_values), "unmatched": unmatched}
