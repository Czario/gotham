"""Verify a reported value against its exact visible SEC inline-XBRL cell."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from soupsieve import SelectorSyntaxError
from playwright.sync_api import Error as PlaywrightError, sync_playwright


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


class SignVerificationError(ValueError):
    """The source cell cannot establish the value's displayed sign."""


def _rendered_cells(
    html: str, *, script_urls: set[str], image_urls: set[str], document_url: str,
) -> dict[str, dict[str, Any]]:
    scripted = bool(script_urls)
    failures: list[str] = []
    asset_cache: dict[str, tuple[bytes, str]] = {}
    asset_attempts = 0

    def handle_request(route: Any) -> None:
        nonlocal asset_attempts
        request = route.request
        url = request.url
        if request.method == "GET" and url == document_url and request.resource_type == "document":
            route.fulfill(
                status=200, content_type="text/html; charset=utf-8", body=html,
                headers={"Content-Security-Policy": (
                    "default-src 'none'; script-src https://www.sec.gov https://sec.gov; "
                    "style-src 'unsafe-inline'; img-src https://www.sec.gov https://sec.gov; "
                    "connect-src 'none'; worker-src 'none'; frame-src 'none'; "
                    "object-src 'none'; base-uri 'none'; form-action 'none'"
                )},
            )
            return
        allowed = (
            request.method == "GET"
            and ((request.resource_type == "script" and url in script_urls)
                 or (request.resource_type == "image" and url in image_urls))
        )
        parsed = urlsplit(url)
        try:
            port = parsed.port
        except ValueError:
            failures.append("blocked rendering request: invalid port")
            route.abort()
            return
        if (not allowed or parsed.scheme != "https" or parsed.hostname not in {"www.sec.gov", "sec.gov"}
                or parsed.username or parsed.password or port not in (None, 443)):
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
                from utilities.sec_rate_limiter import _global_rate_limiter
                _global_rate_limiter.acquire()
                with requests.Session() as session:
                    session.trust_env = False
                    with session.get(
                        url, headers={"User-Agent": "statements@colab.net"},
                        timeout=15, allow_redirects=False, stream=True,
                    ) as response:
                        if response.status_code != 200:
                            raise SignVerificationError(f"SEC asset returned HTTP {response.status_code}")
                        content_type = response.headers.get("Content-Type", "").lower()
                        if request.resource_type == "image" and not content_type.startswith("image/"):
                            raise SignVerificationError("SEC image has an unsupported content type")
                        if request.resource_type == "script" and not any(
                            kind in content_type for kind in ("javascript", "ecmascript")
                        ):
                            raise SignVerificationError("SEC script has an unsupported content type")
                        chunks: list[bytes] = []
                        size = 0
                        for chunk in response.iter_content(chunk_size=65536):
                            size += len(chunk)
                            if size > 10_000_000:
                                raise SignVerificationError("SEC asset exceeds size limit")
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
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, chromium_sandbox=scripted)
            try:
                context = browser.new_context(java_script_enabled=scripted, service_workers="block")
                if scripted:
                    context.route("**/*", handle_request)
                    def block_websocket(ws: Any) -> None:
                        failures.append("blocked rendering WebSocket")
                        ws.close()
                    context.route_web_socket("**/*", block_websocket)
                else:
                    context.route("**/*", lambda route: route.abort())
                page = context.new_page()
                if scripted:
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
                    page.on("pageerror", lambda exc: failures.append(f"rendering script failed: {exc}"))
                    page.goto(document_url, wait_until="networkidle", timeout=60_000)
                    if failures:
                        raise SignVerificationError("; ".join(failures[:5]))
                else:
                    page.set_content(html, wait_until="domcontentloaded", timeout=60_000)
                return page.evaluate("""() => {
                    const counts = new Map();
                    for (const element of document.querySelectorAll('[id]')) {
                        counts.set(element.id, (counts.get(element.id) || 0) + 1);
                    }
                    const result = {};
                    for (const fact of document.querySelectorAll('[id]')) {
                        if (fact.tagName.toLowerCase() !== 'ix:nonfraction') continue;
                        const cell = fact.closest('td, th');
                        if (!cell || counts.get(fact.id) !== 1) continue;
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
                        result[fact.id] = {
                            visible: visible(fact) && textNodesVisible && siblingsVisible && !siblingGeneratedContent,
                            text: cell.innerText,
                            context: fact.getAttribute('contextRef'),
                            concept: fact.getAttribute('name'),
                            previous: cell.previousElementSibling?.textContent.trim() || '',
                            following: cell.nextElementSibling?.textContent.trim() || ''
                        };
                    }
                    return result;
                }""")
            finally:
                browser.close()
    except (PlaywrightError, RuntimeError) as exc:
        raise SignVerificationError(f"SEC HTML rendering failed: {exc}") from exc


def reject_unverified_value(description: str) -> None:
    raise SignVerificationError(f"{description} has no verified SEC HTML cell")


@dataclass(frozen=True)
class VerifiedSign:
    value: float
    fact_id: str
    context_id: str
    concept: str
    displayed_text: str


class SecHtmlSignVerifier:
    """Match the selected XBRL fact, not a concept or a neighboring period."""

    def __init__(self, html: str | None, *, cik: str | None = None,
                 accession_number: str | None = None):
        if not isinstance(html, str) or not html.strip():
            raise SignVerificationError("SEC HTML is unavailable")
        html = strip_sec_cdn_telemetry(html)
        soup = BeautifulSoup(html, "html.parser")
        scripts = soup.find_all("script")
        if any(not script.get("src") or script.get_text(strip=True) for script in scripts) or soup.find(
            lambda tag: any(re.fullmatch(r"on[a-z]+", str(attr), re.IGNORECASE)
                            for attr in tag.attrs)
        ):
            raise SignVerificationError("inline scripts or event handlers cannot be verified")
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
                    self._hidden_nodes.update(id(node) for node in soup.select(selector.strip()))
                except (SelectorSyntaxError, NotImplementedError) as exc:
                    raise SignVerificationError("hidden CSS selector cannot be verified") from exc
        self._contexts: dict[str, list[Any]] = {}
        for context in soup.find_all(lambda tag: tag.name and tag.name.lower() == "xbrli:context"):
            context_id = context.get("id")
            if context_id:
                self._contexts.setdefault(str(context_id), []).append(context)
        self._facts: dict[str, list[Any]] = {}
        for fact in soup.find_all(lambda tag: tag.name and tag.name.lower() == "ix:nonfraction"):
            fact_id = fact.get("id")
            if fact_id:
                self._facts.setdefault(str(fact_id), []).append(fact)
        self._rendered = _rendered_cells(
            html, script_urls=script_urls, image_urls=image_urls, document_url=document_url,
        ) if self._facts else {}

    def verify(
        self, *, fact_id: str, context_id: str, concept: str, value: float,
        reporting_period: dict[str, Any] | None = None,
        form_type: str | None = None, statement_type: str | None = None,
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
            self._verify_context(context_id, reporting_period, form_type, statement_type, dimensions)
        for node in [fact, *fact.parents]:
            if getattr(node, "name", None) is None:
                continue
            style = str(node.get("style") or "")
            if (node.has_attr("hidden") or node.name.lower() == "ix:hidden"
                    or id(node) in self._hidden_nodes or _HIDDEN_STYLE.search(style)):
                raise SignVerificationError("fact is hidden in SEC HTML")
        cell = fact.find_parent(["td", "th"])
        if cell is None or cell.find_parent("table") is None:
            raise SignVerificationError("fact is not in an SEC HTML table cell")
        rendered = self._rendered.get(str(fact_id))
        if not rendered or not rendered.get("visible"):
            raise SignVerificationError("fact is not visible in the rendered SEC HTML")
        if rendered.get("context") != context_id or rendered.get("concept") != concept:
            raise SignVerificationError("rendered fact identity does not match SEC HTML")
        if re.sub(r"\s+", "", str(rendered.get("text") or "")) != re.sub(
            r"\s+", "", cell.get_text("", strip=True)
        ):
            raise SignVerificationError("rendered cell text does not match HTML")
        if len(cell.find_all(lambda tag: tag.name and tag.name.lower() == "ix:nonfraction")) != 1:
            raise SignVerificationError("cell contains multiple numeric facts")
        for node in cell.find_all(True):
            if (node.has_attr("hidden") or id(node) in self._hidden_nodes
                    or _HIDDEN_STYLE.search(str(node.get("style") or ""))):
                raise SignVerificationError("cell contains hidden content")

        text = cell.get_text("", strip=True).replace("\xa0", "").strip()
        previous = cell.find_previous_sibling(["td", "th"])
        following = cell.find_next_sibling(["td", "th"])
        if (re.sub(r"\s+", "", str(rendered.get("previous") or ""))
                != re.sub(r"\s+", "", previous.get_text("", strip=True) if previous else "")
                or re.sub(r"\s+", "", str(rendered.get("following") or ""))
                != re.sub(r"\s+", "", following.get_text("", strip=True) if following else "")):
            raise SignVerificationError("rendered adjacent cell text does not match HTML")
        if any(sibling is not None and sibling.get_text("", strip=True) in {"-", "−"}
               for sibling in (previous, following)):
            raise SignVerificationError("standalone adjacent minus sign is ambiguous")
        if previous is not None and previous.get_text("", strip=True) == "(":
            if any(node.has_attr("hidden") or id(node) in self._hidden_nodes
                   or _HIDDEN_STYLE.search(str(node.get("style") or ""))
                   for node in [previous, *previous.find_all(True)]):
                raise SignVerificationError("opening parenthesis visibility is ambiguous")
            text = "(" + text
        if following is not None and following.get_text("", strip=True) == ")":
            if any(node.has_attr("hidden") or id(node) in self._hidden_nodes
                   or _HIDDEN_STYLE.search(str(node.get("style") or ""))
                   for node in [following, *following.find_all(True)]):
                raise SignVerificationError("closing parenthesis visibility is ambiguous")
            text += ")"
        compact = re.sub(r"[\s$€£¥]", "", text)
        parenthesized = compact.startswith("(") and compact.endswith(")")
        if "(" in compact or ")" in compact:
            if not parenthesized or compact.count("(") != 1 or compact.count(")") != 1:
                raise SignVerificationError("incomplete or ambiguous parentheses")
            compact = compact[1:-1]
        negative = parenthesized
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
            raise SignVerificationError("invalid numeric value or inline-XBRL scale") from exc
        if not supplied.is_finite() or abs(supplied) != displayed:
            raise SignVerificationError("cell magnitude differs from extracted value")
        signed = -abs(float(value)) if negative else abs(float(value))
        return VerifiedSign(signed, str(fact_id), str(context_id), str(concept), text)

    def _verify_context(
        self, context_id: str, period: dict[str, Any], form_type: str | None,
        statement_type: str | None, dimensions: dict[str, Any] | None,
    ) -> None:
        contexts = self._contexts.get(context_id, [])
        if len(contexts) != 1:
            raise SignVerificationError("context ID is missing or ambiguous in SEC HTML")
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
                raise SignVerificationError("invalid or missing context period date") from exc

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
                raise SignVerificationError("duration context does not match an instant statement")
            if start is None:
                raise SignVerificationError("context duration start is missing")
            context_start = parse_date(start.get_text(strip=True))
            if period.get("start_date") and context_start != parse_date(period["start_date"]):
                raise SignVerificationError("context start date does not match target period")
            days = (context_end - context_start).days
            form = str(form_type or "").upper()
            if form in {"10-K", "10-K/A", "20-F", "20-F/A"} and not 340 <= days <= 380:
                raise SignVerificationError("context is not an annual duration")
            if form in {"10-Q", "10-Q/A"} and not 75 <= days <= 116:
                raise SignVerificationError("context is not a quarterly duration")
        elif statement_type in {"income", "cashflow"}:
            raise SignVerificationError("instant context does not match a duration statement")

        def qname(value: Any) -> tuple[str, str]:
            name = str(value).strip()
            if ":" not in name:
                raise SignVerificationError("dimension QName has no namespace prefix")
            prefix, local = name.split(":", 1)
            for node in [context, *context.parents]:
                namespace = node.get(f"xmlns:{prefix.lower()}") if getattr(node, "name", None) else None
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
        expected = {qname(axis): qname(member) for axis, member in (dimensions or {}).items()}
        if len(expected) != len(dimensions or {}):
            raise SignVerificationError("ambiguous target dimensions")
        if actual_dimensions != expected:
            raise SignVerificationError("context dimensions do not match target dimensions")

    def verify_unique(
        self, *, concept: str, value: float, reporting_period: dict[str, Any],
        form_type: str, statement_type: str, dimensions: dict[str, Any],
    ) -> VerifiedSign:
        if not concept:
            raise SignVerificationError("missing source concept identity")
        matches: list[VerifiedSign] = []
        for facts in self._facts.values():
            for fact in facts:
                if fact.get("name") != concept:
                    continue
                try:
                    matches.append(self.verify(
                        fact_id=str(fact.get("id") or ""),
                        context_id=str(fact.get("contextref") or ""),
                        concept=concept, value=value,
                        reporting_period=reporting_period, form_type=form_type,
                        statement_type=statement_type, dimensions=dimensions,
                    ))
                except SignVerificationError:
                    continue
        if len(matches) != 1:
            raise SignVerificationError("no unique SEC HTML cell matches the value and context")
        return matches[0]


def verify_statement_bundle(bundle: Any, verifier: SecHtmlSignVerifier) -> dict[str, Any]:
    """Withhold unverified values and apply the source-cell sign to verified facts."""
    withheld: list[dict[str, str]] = []
    verified_values: dict[str, float] = {}

    def verify_item(item: dict[str, Any], concept: str, period: dict[str, Any],
                    form_type: str | None) -> bool:
        value = item.get("value")
        if value is None:
            return False
        try:
            if item.get("calculated") or isinstance(value, bool):
                raise SignVerificationError("calculated or non-numeric value has no source cell")
            dimensions = item.get("dimensions") if isinstance(item.get("dimensions"), dict) else {}
            details = item.get("dimension_details")
            if dimensions and isinstance(details, dict) and details:
                if set(dimensions) != set(details):
                    raise SignVerificationError("dimension details do not match target dimensions")
                dimensions = {
                    info.get("axis_qname") or axis:
                    info.get("member_qname") or info.get("typed_value") or dimensions.get(axis)
                    for axis, info in details.items() if isinstance(info, dict)
                }
            match = verifier.verify(
                fact_id=item.get("fact_id") or "",
                context_id=item.get("context_id") or "",
                concept=item.get("source_concept") or item.get("concept_name") or concept,
                value=value,
                reporting_period=period,
                form_type=form_type,
                statement_type=getattr(bundle, "statement_type", None),
                dimensions=dimensions,
            )
        except SignVerificationError as exc:
            withheld.append({"concept": concept, "reason": str(exc)})
            return False
        item["value"] = match.value
        item["sec_html_sign"] = {
            "fact_id": match.fact_id,
            "context_id": match.context_id,
            "concept": match.concept,
            "displayed_text": match.displayed_text,
        }
        verified_values[match.fact_id] = match.value
        return True

    primary_period = getattr(bundle, "reporting_period", None) or {}
    primary_form = getattr(bundle, "form_type", None)
    for item in getattr(bundle, "concepts", None) or []:
        if not isinstance(item, dict):
            continue
        concept = str(item.get("concept") or "")
        if item.get("value") is not None and not verify_item(item, concept, primary_period, primary_form):
            item["value"] = None
        facts = item.get("dimensional_facts")
        if isinstance(facts, list):
            item["dimensional_facts"] = [
                fact for fact in facts
                if isinstance(fact, dict) and (
                    fact.get("value") is None or verify_item(fact, concept, primary_period, primary_form)
                )
            ]

    primary_withheld = list(withheld)
    for period in getattr(bundle, "comparative_periods", None) or []:
        if not isinstance(period, dict):
            continue
        for key in ("concepts", "dimensional_facts"):
            accepted = []
            for entry in period.get(key) or []:
                if not isinstance(entry, dict):
                    continue
                fact = entry if key == "concepts" else entry.get("dimension_data")
                if not isinstance(fact, dict) or fact.get("value") is None:
                    continue
                concept = str(entry.get("concept") or entry.get("parent_concept") or "")
                if period.get("period_kind") in ("ytd_6m", "ytd_9m"):
                    withheld.append({"concept": concept, "reason": "derived quarterly value has no source cell"})
                elif verify_item(fact, concept, period.get("reporting_period") or {},
                                 period.get("target_form_type")):
                    accepted.append(entry)
            period[key] = accepted

    values = getattr(bundle, "values", None)
    if isinstance(values, list):
        filtered = []
        for item in values:
            if isinstance(item, dict) and item.get("fact_id") in verified_values:
                item["value"] = verified_values[item["fact_id"]]
                filtered.append(item)
        bundle.values = filtered
    return {"verified": len(verified_values), "withheld": withheld, "primary_withheld": primary_withheld}
