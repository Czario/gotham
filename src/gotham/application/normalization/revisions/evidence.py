"""Evidence-based Revision & Comparative Revision Detection Engine.

Separates XBRL value delta detection from accounting-evidence verification:
  * XBRL tells you what number was reported.
  * Filing disclosures (8-K Item 4.02 body text, 10-K/A & 10-Q/A explanatory
    notes, 10-K cover-page error-correction flags, Notes to Financial
    Statements / adjustment tables, and targeted LLM line-item verification)
    establish WHY that number changed.

Classifications (``revision_type``):
  - ``FORMAL_RESTATEMENT``           : Big-R formal revision (8-K Item 4.02 non-reliance,
                                       or 10-K/A / 10-Q/A with error-correction disclosure).
  - ``PRIOR_PERIOD_ERROR_REVISION``  : Little-r error correction / revision disclosed in Notes
                                       (e.g. "as previously reported" -> "as revised" table or
                                       immaterial error correction disclosure).
  - ``RECLASSIFICATION``             : Prior-period reclassification to conform to current
                                       presentation (not an accounting error).
  - ``COMPARATIVE_CHANGE_UNCONFIRMED``: Same concept/period/unit/dimensions changed in a later
                                       filing, but no supporting disclosure was found.
  - ``XBRL_MAPPING_DIFFERENCE``      : Artifact (sign/split/stale pre-fix extraction) rather
                                       than an actual filing revision.
  - ``NO_CHANGE``                    : Values agree within rounding tolerance.

Verification confidence (``verification_status``):
  - ``CONFIRMED``  : Explicit 8-K Item 4.02 covering this period, amendment error-correction
                     disclosure, matching Note adjustment table, or LLM-confirmed line-item
                     disclosure found.
  - ``PROBABLE``   : Supporting revision/reclassification disclosure exists in the filing,
                     but exact line-item attribution was not conclusively established.
  - ``UNVERIFIED`` : Values differ, but no sufficient filing disclosure establishes why.
"""

from __future__ import annotations

from gotham.application.ports import HttpGateway
from gotham.domain.filings.sec_identity import DEFAULT_SEC_USER_AGENT
from gotham.harness.models.llm_json import parse_llm_json
import logging
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


# ── Classification & Confidence Constants ───────────────────────────────────

FORMAL_RESTATEMENT = "FORMAL_RESTATEMENT"
PRIOR_PERIOD_ERROR_REVISION = "PRIOR_PERIOD_ERROR_REVISION"
RECLASSIFICATION = "RECLASSIFICATION"
COMPARATIVE_CHANGE_UNCONFIRMED = "COMPARATIVE_CHANGE_UNCONFIRMED"
XBRL_MAPPING_DIFFERENCE = "XBRL_MAPPING_DIFFERENCE"
NO_CHANGE = "NO_CHANGE"
# Recasts of prior periods (D-152)
DISCONTINUED_OPERATIONS = "DISCONTINUED_OPERATIONS"
ACCOUNTING_CHANGE = "ACCOUNTING_CHANGE"
SEGMENT_RECAST = "SEGMENT_RECAST"
STOCK_SPLIT = "STOCK_SPLIT"

_VALID_REVISION_TYPES = frozenset(
    {
        FORMAL_RESTATEMENT,
        PRIOR_PERIOD_ERROR_REVISION,
        RECLASSIFICATION,
        COMPARATIVE_CHANGE_UNCONFIRMED,
        XBRL_MAPPING_DIFFERENCE,
        NO_CHANGE,
        DISCONTINUED_OPERATIONS,
        ACCOUNTING_CHANGE,
        SEGMENT_RECAST,
        STOCK_SPLIT,
    }
)

CONFIRMED = "CONFIRMED"
PROBABLE = "PROBABLE"
UNVERIFIED = "UNVERIFIED"

_VALID_VERIFICATION_STATUSES = frozenset({CONFIRMED, PROBABLE, UNVERIFIED})

EVIDENCE_8K_ITEM_4_02 = "8-K_ITEM_4_02"
EVIDENCE_AMENDMENT = "AMENDMENT_10KA_10QA"
EVIDENCE_COVER_PAGE = "COVER_PAGE_CHECKBOX"
EVIDENCE_ADJUSTMENT_TABLE = "ADJUSTMENT_TABLE"
EVIDENCE_FOOTNOTE_DISCLOSURE = "FOOTNOTE_DISCLOSURE"
EVIDENCE_LLM_VERIFIED = "LLM_DISCLOSURE_VERIFICATION"
EVIDENCE_NONE = "NONE"


# ── Disclosure Pattern Matchers ─────────────────────────────────────────────

_FORMAL_RESTATEMENT_RX = re.compile(
    r"(?:non[- ]?reliance\s+on\s+previously\s+issued|"
    r"should\s+no\s+longer\s+be\s+relied\s+upon|"
    r"restatement\s+of\s+(?:previously\s+issued|prior[- ]?period)|"
    r"restated\s+(?:consolidated\s+)?financial\s+statements|"
    r"item\s+4\.02\b)",
    re.IGNORECASE,
)

_ERROR_REVISION_RX = re.compile(
    r"(?:correction\s+of\s+(?:an\s+)?(?:immaterial\s+)?error|"
    r"error\s+correction|"
    r"revision\s+of\s+(?:previously\s+issued|prior[- ]?period)|"
    r"prior[- ]?period\s+adjustment|"
    r"immaterial\s+(?:error|correction|revision)|"
    r"revised\s+prior[- ]?period\s+(?:consolidated\s+)?financial\s+statements)",
    re.IGNORECASE,
)

_RECLASSIFICATION_RX = re.compile(
    r"(?:certain\s+prior[- ]?period\s+(?:amounts|balances|figures)\s+have\s+been\s+reclassified|"
    r"certain\s+prior\s+year\s+(?:amounts|balances|figures)\s+have\s+been\s+reclassified|"
    r"reclassified\s+to\s+conform\s+to\s+(?:the\s+)?current[- ]?(?:period|year)|"
    r"reclassification\s+of\s+prior[- ]?period|"
    r"have\s+been\s+reclassified\s+to\s+conform)",
    re.IGNORECASE,
)

_DISCONTINUED_OPS_RX = re.compile(
    r"(?:(?:recast|reclassified|restated|retrospectively\s+(?:adjusted|revised|recast)|"
    r"(?:re)?presented)[^.]{0,100}discontinued\s+operations?|"
    r"discontinued\s+operations?[^.]{0,100}(?:recast|retrospectively|prior\s+periods?))",
    re.IGNORECASE,
)

_ACCOUNTING_CHANGE_RX = re.compile(
    r"(?:adopt(?:ed|ion\s+of)\s+(?:asu|accounting\s+standards?\s+update|the\s+new\s+"
    r"(?:standard|guidance))[^.]{0,160}(?:full\s+retrospective|retrospectively|"
    r"prior\s+periods?\s+(?:have\s+been|were)\s+(?:adjusted|recast|restated))|"
    r"(?:full\s+)?retrospective(?:ly)?\s+(?:basis|method|transition|adoption)"
    r"[^.]{0,120}(?:asu|standard|guidance))",
    re.IGNORECASE,
)

_SEGMENT_RECAST_RX = re.compile(
    r"(?:segment[^.]{0,120}(?:recast|retrospectively\s+(?:adjusted|revised|recast)|"
    r"have\s+been\s+revised)|(?:recast|retrospectively\s+(?:adjusted|revised))"
    r"[^.]{0,120}(?:reportable|operating)\s+segments?)",
    re.IGNORECASE,
)

_SPLIT_NUM = (
    r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"fifteen|twenty(?:[- ]five)?|thirty|forty|fifty|(?:one[- ])?hundred)"
)

# Forward and reverse splits, and the wording foreign filers use: share
# consolidation or subdivision, bonus issues and ADS ratio changes (D-153).
_STOCK_SPLIT_RX = re.compile(
    rf"(?:\b{_SPLIT_NUM}[- ]for[- ]{_SPLIT_NUM}\b[^.]{{0,40}}(?:stock|share)\s+split|"
    r"(?:stock|share)\s+split[^.]{0,120}retroactive|"
    r"share\s+(?:consolidation|subdivision)|"
    r"(?:consolidation|subdivision)\s+of\s+(?:our\s+|the\s+company'?s\s+)?"
    r"(?:ordinary\s+|common\s+)?shares|"
    r"bonus\s+(?:issue|shares)|"
    r"\bADS\s+ratio|ratio\s+of\s+(?:ADSs?|American\s+Depositary\s+Shares?)\s+to)",
    re.IGNORECASE,
)

_PER_SHARE_RX = re.compile(r"share|\beps\b|\bads\b|\badr\b|depositary", re.IGNORECASE)

# (category, pattern) in the order they are tried after error notes
_RECAST_RULES = (
    (DISCONTINUED_OPERATIONS, _DISCONTINUED_OPS_RX),
    (ACCOUNTING_CHANGE, _ACCOUNTING_CHANGE_RX),
    (SEGMENT_RECAST, _SEGMENT_RECAST_RX),
)


def _is_split_ratio(a: Optional[float], b: Optional[float]) -> bool:
    """True when ``a`` and ``b`` differ by a whole split ratio (2:1 or more)."""
    if not a or not b or a * b < 0:
        return False
    ratio = max(abs(a), abs(b)) / min(abs(a), abs(b))
    nearest = round(ratio)
    return nearest >= 2 and abs(ratio - nearest) / nearest <= 0.003


def _recast_evidence(
    visible_lines: Sequence[str],
    *,
    original_value: Optional[float],
    latest_value: Optional[float],
    concept: Optional[str],
    label: Optional[str],
    accession: Optional[str],
    filing_date: Optional[str],
) -> Optional["RevisionEvidence"]:
    """A recast of prior periods the filing discloses (D-152), if any."""
    found: Optional[Tuple[str, str]] = None
    for category, rx in _RECAST_RULES:
        quote = _find_matching_line(visible_lines, rx)
        if quote:
            found = (category, quote)
            break
    if found is None:
        name = f"{concept or ''} {label or ''}"
        quote = _find_matching_line(visible_lines, _STOCK_SPLIT_RX)
        if (
            quote
            and _PER_SHARE_RX.search(name)
            and _is_split_ratio(original_value, latest_value)
        ):
            found = (STOCK_SPLIT, quote)
    if found is None:
        return None
    return RevisionEvidence(
        revision_type=found[0],
        verification_status=PROBABLE,
        evidence_type=EVIDENCE_FOOTNOTE_DISCLOSURE,
        evidence_accession=accession,
        evidence_filing_date=filing_date or None,
        evidence_text=found[1],
    )


_COVER_PAGE_ERROR_FLAG_RX = re.compile(
    r"(?:reflect\s+the\s+correction\s+of\s+an\s+error\s+to\s+previously\s+issued\s+financial\s+statements|"
    r"ErrorCorrectionFlag|RestatementForErrorCorrection)",
    re.IGNORECASE,
)

_PREV_REPORTED_HDR_RX = re.compile(
    r"\b(?:as\s+)?previously\s+reported\b", re.IGNORECASE
)
_REVISED_HDR_RX = re.compile(
    r"\b(?:as\s+(?:restated|revised|adjusted|reclassified)|restated|revised)\b",
    re.IGNORECASE,
)

_GENERIC_CANDIDATE_RX = re.compile(
    r"(?:reclassif|restat|revis|prior[- ]?period|previously\s+reported|"
    r"error\s+correction|immaterial\s+error|non[- ]?reliance|item\s+4\.02|"
    r"conform(?:ed)?\s+to|presented\s+separately|separately\s+presented|"
    r"retrospectiv|recast|disaggregat|adopted\s+asu|accounting\s+standards?\s+update)",
    re.IGNORECASE,
)

_NOTE1_HEADER_RX = re.compile(
    r"(?:note\s+1\b|basis\s+of\s+presentation|summary\s+of\s+significant\s+accounting\s+policies|"
    r"reclassifications?\s+and\s+revision)",
    re.IGNORECASE,
)

# ── In-Memory SEC HTML Cache ────────────────────────────────────────────────

_SEC_HTML_CACHE_LOCK = threading.Lock()
_SEC_HTML_CACHE: Dict[Tuple[str, str], Optional[str]] = {}
_SEC_HTML_CACHE_MAX = 64

_STOPWORDS = frozenset(
    {
        "and",
        "or",
        "the",
        "of",
        "in",
        "to",
        "for",
        "from",
        "net",
        "total",
        "other",
        "assets",
        "liabilities",
        "current",
        "noncurrent",
        "us",
        "gaap",
        "custom",
        "deferred",
        "accrued",
        "expenses",
        "income",
        "loss",
    }
)


@dataclass(frozen=True)
class RevisionEvidence:
    revision_type: str
    verification_status: str
    evidence_type: str
    evidence_accession: Optional[str] = None
    evidence_filing_date: Optional[str] = None
    evidence_text: Optional[str] = None
    llm_verified: bool = False

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "revision_type": self.revision_type,
            "verification_status": self.verification_status,
            "evidence_type": self.evidence_type,
        }
        if self.evidence_accession:
            out["evidence_accession"] = self.evidence_accession
        if self.evidence_filing_date:
            out["evidence_filing_date"] = self.evidence_filing_date
        if self.evidence_text:
            out["evidence_text"] = self.evidence_text
        if self.llm_verified:
            out["llm_verified"] = True
        return out


# ── SEC Document Fetching & HTML Helpers ────────────────────────────────────


def _sec_headers(user_agent: Optional[str] = None) -> Dict[str, str]:
    ua = user_agent or DEFAULT_SEC_USER_AGENT
    return {"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}


def _rate_limited_get(
    url: str,
    timeout: int = 20,
    *,
    user_agent: Optional[str] = None,
    http: Optional[HttpGateway] = None,
) -> Any:
    """GET an SEC URL through *http* (F2, D-138). The gateway applies the
    shared SEC rate limit. No gateway means no network: ``None``."""
    if http is None:
        logger.debug("SEC GET %s skipped: no HTTP gateway", url)
        return None
    try:
        resp = http.get(url, headers=_sec_headers(user_agent), timeout=timeout)
        if resp.status_code == 200:
            return resp
        logger.debug("SEC GET %s returned HTTP %s", url, resp.status_code)
        return None
    except Exception as exc:
        logger.debug("SEC GET %s failed: %s", url, exc)
        return None


def fetch_sec_filing_html(
    cik: Optional[str],
    accession_number: Optional[str],
    primary_document: Optional[str] = None,
    *,
    fetcher: Optional[Callable[[str, str, Optional[str]], Optional[str]]] = None,
    user_agent: Optional[str] = None,
    http: Optional[HttpGateway] = None,
) -> Optional[str]:
    """Fetch and cache the primary HTML document for an SEC filing (8-K, 10-K, 10-Q).

    *user_agent*: the configured ``SEC_USER_AGENT`` (the caller reads it);
    empty or ``None`` means ``DEFAULT_SEC_USER_AGENT``.
    """
    if not cik or not accession_number:
        return None
    cik_digits = str(cik).strip().lstrip("0") or "0"
    acc = str(accession_number).strip()
    cache_key = (cik_digits, acc)

    if fetcher is not None:
        return fetcher(cik_digits, acc, primary_document)
    if http is None:  # F2 (D-138): no gateway, no network, nothing cached
        return None

    with _SEC_HTML_CACHE_LOCK:
        if cache_key in _SEC_HTML_CACHE:
            return _SEC_HTML_CACHE[cache_key]

    acc_nodash = acc.replace("-", "")
    doc_name = str(primary_document or "").strip()

    if not doc_name:
        index_url = f"https://www.sec.gov/Archives/edgar/data/{cik_digits}/{acc_nodash}/index.json"
        idx_resp = _rate_limited_get(
            index_url, timeout=15, user_agent=user_agent, http=http
        )
        if idx_resp is not None:
            try:
                items = (idx_resp.json().get("directory") or {}).get("item") or []
                htm_candidates = [
                    it
                    for it in items
                    if isinstance(it, dict)
                    and str(it.get("name") or "").lower().endswith((".htm", ".html"))
                    and "index" not in str(it.get("name") or "").lower()
                    and not str(it.get("name") or "").lower().startswith("r")
                ]
                htm_candidates.sort(key=lambda x: int(x.get("size") or 0), reverse=True)
                if htm_candidates:
                    doc_name = str(htm_candidates[0]["name"])
            except Exception as exc:
                logger.debug("Failed to parse index.json for %s: %s", acc, exc)

    html: Optional[str] = None
    if doc_name:
        doc_url = f"https://www.sec.gov/Archives/edgar/data/{cik_digits}/{acc_nodash}/{doc_name}"
        resp = _rate_limited_get(doc_url, timeout=25, user_agent=user_agent, http=http)
        if resp is not None:
            html = resp.text

    with _SEC_HTML_CACHE_LOCK:
        if len(_SEC_HTML_CACHE) >= _SEC_HTML_CACHE_MAX:
            _SEC_HTML_CACHE.pop(next(iter(_SEC_HTML_CACHE)))
        _SEC_HTML_CACHE[cache_key] = html
    return html


def html_to_plain_lines(html: Optional[str]) -> List[str]:
    """Convert SEC HTML into clean non-empty text lines."""
    if not html:
        return []
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "ix:header", "ix:hidden"]):
        tag.decompose()
    raw = soup.get_text(separator="\n")
    lines: List[str] = []
    for ln in raw.splitlines():
        cleaned = re.sub(r"\s+", " ", ln).strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def extract_item_402_excerpt(html: Optional[str], max_chars: int = 6000) -> str:
    """Extract the Item 4.02 section text from a Form 8-K HTML body."""
    lines = html_to_plain_lines(html)
    if not lines:
        return ""
    joined = "\n".join(lines)
    m = re.search(r"item\s+4\.02\b", joined, re.IGNORECASE)
    if m:
        start = max(0, m.start() - 120)
        return joined[start : start + max_chars]
    return joined[:max_chars]


def _item_402_matches_period(
    body_text: str,
    period_end: Optional[str] = None,
    fiscal_year: Optional[int] = None,
) -> bool:
    """Confirm that an 8-K Item 4.02 body plausibly covers the affected period.

    If we know the affected fiscal year (from ``fiscal_year`` or ``period_end``),
    require that year to appear in the 8-K text (so an unrelated Item 4.02 from
    the same date window about a different year does not over-match).
    """
    if not body_text:
        return True
    target_year: Optional[str] = None
    if fiscal_year:
        target_year = str(fiscal_year)
    elif period_end and len(str(period_end)) >= 4 and str(period_end)[:4].isdigit():
        target_year = str(period_end)[:4]
    if not target_year:
        return True
    return bool(re.search(rf"\b{re.escape(target_year)}\b", body_text))


def extract_item_402_filings(submissions_filings: Any) -> List[Dict[str, str]]:
    """Extract Form 8-K filings containing Item 4.02 (Non-Reliance) from SEC submissions.

    Accepts either:
    - A list of filing dicts (``[{"form": "8-K", "items": ["4.02"], ...}]``), OR
    - Raw SEC submissions ``company_data`` / ``filings`` / ``recent`` dict with parallel arrays
      (``{"form": [...], "accessionNumber": [...], "filingDate": [...], "items": [...], "primaryDocument": [...]}``).
    """
    records: List[Dict[str, Any]] = []
    if isinstance(submissions_filings, dict):
        # Unwrap company_data -> filings -> recent if passed directly
        recent = submissions_filings
        if "filings" in recent and isinstance(recent["filings"], dict):
            recent = recent["filings"]
        if "recent" in recent and isinstance(recent["recent"], dict):
            recent = recent["recent"]
        forms = recent.get("form") or []
        accs = recent.get("accessionNumber") or []
        fds = recent.get("filingDate") or []
        items_col = recent.get("items") or []
        pdocs = recent.get("primaryDocument") or []
        for idx, form in enumerate(forms):
            records.append(
                {
                    "form": form,
                    "accessionNumber": accs[idx] if idx < len(accs) else "",
                    "filingDate": fds[idx] if idx < len(fds) else "",
                    "items": items_col[idx] if idx < len(items_col) else [],
                    "primaryDocument": pdocs[idx] if idx < len(pdocs) else "",
                }
            )
    elif isinstance(submissions_filings, (list, tuple)):
        records = [f for f in submissions_filings if isinstance(f, dict)]

    out: List[Dict[str, str]] = []
    for f in records:
        form = str(f.get("form") or f.get("form_type") or "").upper()
        if not form.startswith("8-K"):
            continue
        items = f.get("items") or []
        if isinstance(items, str):
            items_list = [x.strip() for x in items.split(",")]
        elif isinstance(items, (list, tuple, set)):
            items_list = [str(x).strip() for x in items]
        else:
            items_list = []
        if any(it == "4.02" or it.startswith("4.02") for it in items_list):
            acc = str(
                f.get("accessionNumber") or f.get("accession_number") or ""
            ).strip()
            fd = str(f.get("filingDate") or f.get("filing_date") or "").strip()[:10]
            pdoc = str(
                f.get("primaryDocument") or f.get("primary_document") or ""
            ).strip()
            if acc:
                entry = {"accession_number": acc, "filing_date": fd, "form_type": form}
                if pdoc:
                    entry["primary_document"] = pdoc
                out.append(entry)
    return out


# ── Numeric & Table Matchers ────────────────────────────────────────────────


def _format_candidate_displays(value: Optional[float]) -> List[str]:
    """Return likely printed numeric strings (raw, thousands, millions) for table matching."""
    if value is None:
        return []
    try:
        mag = abs(float(value))
    except (TypeError, ValueError):
        return []
    if mag == 0:
        return ["0"]
    cands: List[str] = []
    for div in (1.0, 1_000.0, 1_000_000.0, 1_000_000_000.0):
        scaled = mag / div
        if scaled >= 0.01:
            rounded = round(scaled)
            if abs(scaled - rounded) <= 0.02:
                s = f"{int(rounded):,}"
                if s not in cands:
                    cands.append(s)
            s_dec = f"{scaled:,.1f}".rstrip("0").rstrip(".")
            if s_dec not in cands:
                cands.append(s_dec)
    return cands


def _extract_label_tokens(concept: Optional[str], label: Optional[str]) -> List[str]:
    """Extract informative lowercase keywords from a concept name and/or display label."""
    parts: List[str] = []
    if label:
        parts.extend(re.findall(r"[a-zA-Z]{3,}", str(label).lower()))
    if concept:
        bare = str(concept).split(":")[-1]
        camel_tokens = re.findall(r"[A-Z][a-z]+|[a-z]+", bare)
        parts.extend(t.lower() for t in camel_tokens if len(t) >= 3)
    seen: List[str] = []
    for tok in parts:
        if tok not in _STOPWORDS and tok not in seen:
            seen.append(tok)
    return seen


def check_original_html_stale_extraction(
    original_html: Optional[str],
    *,
    stored_original_value: Optional[float],
    incoming_value: Optional[float],
    concept: Optional[str] = None,
    label: Optional[str] = None,
) -> bool:
    """Return True if the original filing's HTML proves ``stored_original_value``
    was a stale extraction bug and the filing actually reported ``incoming_value``.

    Checks HTML table rows matching the concept/label tokens:
    - ``incoming_value`` MUST appear on a matching row in ``original_html``.
    - ``stored_original_value`` MUST NOT appear on any matching row in ``original_html``.
    """
    if not original_html or stored_original_value is None or incoming_value is None:
        return False
    orig_strs = _format_candidate_displays(stored_original_value)
    inc_strs = _format_candidate_displays(incoming_value)
    if not orig_strs or not inc_strs:
        return False
    tokens = _extract_label_tokens(concept, label)

    try:
        soup = BeautifulSoup(original_html, "lxml")
    except Exception:
        soup = BeautifulSoup(original_html, "html.parser")

    def _has_exact_num(text: str, cands: List[str]) -> bool:
        for c in cands:
            if re.search(rf"(?<![\d,]){re.escape(c)}(?![\d,])", text):
                return True
        return False

    matched_incoming = False
    matched_stored = False

    for tr in soup.find_all("tr"):
        row_text = re.sub(r"\s+", " ", tr.get_text(" ", strip=True))
        if not row_text or len(row_text) > 400:
            continue
        row_low = row_text.lower()
        if tokens:
            hits = sum(1 for tok in tokens if tok in row_low)
            needed = 1 if len(tokens) == 1 else min(2, len(tokens))
            if hits < needed:
                continue
        if _has_exact_num(row_text, orig_strs):
            matched_stored = True
        if _has_exact_num(row_text, inc_strs):
            matched_incoming = True

    return matched_incoming and not matched_stored


def _find_matching_adjustment_table(
    tables: Sequence[Dict[str, Any]],
    original_value: Optional[float],
    latest_value: Optional[float],
) -> Optional[Dict[str, str]]:
    """Scan rendered 2D tables for an 'As Previously Reported' -> 'As Revised' (or 'As Restated') table."""
    orig_strs = _format_candidate_displays(original_value)
    latest_strs = _format_candidate_displays(latest_value)
    for tbl in tables or []:
        rows = tbl.get("rows") or []
        if len(rows) < 2:
            continue
        header_blob = " ".join(" ".join(str(c or "") for c in row) for row in rows[:5])
        title = str(tbl.get("title") or "")
        hdr_full = f"{title} {header_blob}"
        if not (
            _PREV_REPORTED_HDR_RX.search(hdr_full) and _REVISED_HDR_RX.search(hdr_full)
        ):
            continue
        matched_row_text: Optional[str] = None
        for row in rows:
            row_txt = " | ".join(
                str(c or "").strip() for c in row if str(c or "").strip()
            )
            if not row_txt:
                continue
            has_orig = any(s in row_txt for s in orig_strs) if orig_strs else False
            has_latest = (
                any(s in row_txt for s in latest_strs) if latest_strs else False
            )
            if has_orig and has_latest:
                matched_row_text = row_txt
                break
        kind = (
            "formal_restatement"
            if re.search(r"\brestated\b", hdr_full, re.IGNORECASE)
            else (
                "reclassification"
                if re.search(r"\breclassif", hdr_full, re.IGNORECASE)
                else "revision"
            )
        )
        if matched_row_text:
            snippet = f"{title + ': ' if title else ''}{matched_row_text}"[:320]
            return {"matched_exact_row": "yes", "kind": kind, "snippet": snippet}
        snippet = f"Adjustment table found ({title or header_blob[:140]})"[:320]
        return {"matched_exact_row": "no", "kind": kind, "snippet": snippet}
    return None


def _find_matching_line(lines: Sequence[str], rx: re.Pattern[str]) -> Optional[str]:
    for idx, ln in enumerate(lines or []):
        s = str(ln or "").strip()
        if not s or len(s) < 15:
            continue
        if "indicate by check mark" in s.lower():
            continue
        m = rx.search(s)
        if m:
            if len(s) < 90 and idx + 1 < len(lines):
                nxt = str(lines[idx + 1] or "").strip()
                if nxt:
                    s = f"{s} — {nxt}"
            if len(s) <= 360:
                return s
            start = max(0, m.start() - 80)
            end = min(len(s), m.end() + 220)
            prefix = "…" if start > 0 else ""
            suffix = "…" if end < len(s) else ""
            return f"{prefix}{s[start:end].strip()}{suffix}"
    return None


def _names_line_item(
    lines: Sequence[str],
    rx: re.Pattern[str],
    *,
    concept: Optional[str],
    label: Optional[str],
    window: int = 2,
) -> bool:
    """True when a line matching ``rx``, or one of the ``window`` lines after
    it, names every keyword of the line item. With no keywords to check, the
    disclosure is taken as it stands."""
    tokens = _extract_label_tokens(None, label) if label else []
    tokens = tokens or _extract_label_tokens(concept, None)
    if not tokens:
        return True
    texts = [str(ln or "") for ln in lines or []]
    for idx, text in enumerate(texts):
        if not rx.search(text):
            continue
        near = " ".join(texts[idx : idx + 1 + window]).lower()
        if all(re.search(rf"\b{re.escape(t)}s?\b", near) for t in tokens):
            return True
    return False


# ── Targeted LLM Line-Item Verification ─────────────────────────────────────


def _gather_candidate_excerpts(
    visible_lines: Sequence[str],
    *,
    concept: Optional[str] = None,
    label: Optional[str] = None,
    item_402_excerpt: Optional[str] = None,
    rendered_tables: Sequence[Dict[str, Any]] = (),
    max_chars: int = 7500,
) -> str:
    """Collect rich filing context (8-K, Note 1 / Basis of Presentation, line-item
    paragraphs, disclosure paragraphs, and relevant tables) for LLM verification.

    Does NOT restrict the LLM to narrow regex matches — ensures Note 1 and
    line-item-specific paragraphs are always provided so natural-language
    disclosures (e.g. 'presented separately', ASU adoptions, breakouts) are caught.
    """
    chunks: List[str] = []
    used = 0
    seen: set[str] = set()

    def _add(tag: str, text: str) -> None:
        nonlocal used
        t = text.strip()
        if not t or t in seen or used >= max_chars:
            return
        seen.add(t)
        piece = f"[{tag}] {t}"
        if used + len(piece) > max_chars:
            piece = piece[: max(0, max_chars - used)]
        if piece:
            chunks.append(piece)
            used += len(piece) + 1

    if item_402_excerpt:
        _add("8-K Item 4.02", item_402_excerpt[:2000])

    lines_list = [str(ln or "").strip() for ln in (visible_lines or ())]
    tokens = _extract_label_tokens(concept, label)

    # 1. Always include Note 1 / Basis of Presentation block (up to ~2000 chars)
    for idx, s in enumerate(lines_list):
        if len(s) < 8 or "indicate by check mark" in s.lower():
            continue
        if _NOTE1_HEADER_RX.search(s):
            note1_block: List[str] = []
            note1_chars = 0
            for j in range(idx, min(len(lines_list), idx + 25)):
                cand = lines_list[j]
                if not cand:
                    continue
                if j > idx + 2 and re.match(r"^note\s+2\b", cand, re.IGNORECASE):
                    break
                note1_block.append(cand)
                note1_chars += len(cand) + 1
                if note1_chars >= 1800:
                    break
            if note1_block:
                _add("Note 1 / Basis of Presentation", " ".join(note1_block)[:1800])
                break

    # 2. Score disclosure paragraphs AND line-item-specific paragraphs (no regex gate!)
    scored: List[Tuple[int, str]] = []
    for idx, s in enumerate(lines_list):
        if len(s) < 20 or "indicate by check mark" in s.lower():
            continue
        score = 0
        if _FORMAL_RESTATEMENT_RX.search(s):
            score += 6
        if _ERROR_REVISION_RX.search(s):
            score += 5
        if _RECLASSIFICATION_RX.search(s):
            score += 4
        elif _GENERIC_CANDIDATE_RX.search(s):
            score += 3
        s_low = s.lower()
        tok_hits = sum(1 for tok in tokens if tok in s_low) if tokens else 0
        if tok_hits > 0:
            # Give line-item mentions weight even without disclosure keywords
            score += min(6, tok_hits * 3)
        if score == 0:
            continue
        snippet = s
        if len(snippet) < 160 and idx + 1 < len(lines_list) and lines_list[idx + 1]:
            snippet = f"{snippet} {lines_list[idx + 1]}"
        scored.append((score, snippet[:700]))

    scored.sort(key=lambda x: x[0], reverse=True)
    for _, txt in scored[:10]:
        _add("Filing Note", txt)

    # 3. Include any relevant rendered table snippets (adjustment tables or line-item tables)
    for tbl in rendered_tables or ():
        title = str(tbl.get("title") or "")
        rows = tbl.get("rows") or []
        if not rows:
            continue
        hdr_blob = f"{title} " + " ".join(
            " ".join(str(c or "") for c in r) for r in rows[:3]
        )
        hdr_low = hdr_blob.lower()
        is_adj = bool(
            _PREV_REPORTED_HDR_RX.search(hdr_blob) or _REVISED_HDR_RX.search(hdr_blob)
        )
        is_item_tbl = bool(
            tokens and sum(1 for tok in tokens if tok in hdr_low) >= min(2, len(tokens))
        )
        if is_adj or is_item_tbl:
            preview_rows = [
                " | ".join(str(c or "").strip() for c in r if str(c or "").strip())
                for r in rows[:8]
            ]
            _add(
                "Filing Table",
                f"{title}: " + " ; ".join(r for r in preview_rows if r)[:800],
            )

    return "\n\n".join(chunks)


def verify_revision_with_llm(
    *,
    concept: Optional[str],
    label: Optional[str],
    period_end: Optional[str],
    original_value: Optional[float],
    latest_value: Optional[float],
    original_filing_date: Optional[str],
    revising_form_type: Optional[str],
    revising_accession: Optional[str],
    revising_filing_date: Optional[str],
    excerpts: str,
    deterministic_fallback: RevisionEvidence,
    llm_client: Any = None,
    llm_verify_enabled: bool = True,
) -> Optional[RevisionEvidence]:
    """Use the project LLM to verify whether the filing disclosure actually explains
    this specific line item's value change.

    Returns ``None`` on any error so callers always fall back cleanly to deterministic
    evidence.
    """
    if not excerpts or not excerpts.strip():
        return None
    if llm_client is None:
        if not llm_verify_enabled:
            return None
        try:
            from gotham.application.normalization.runtime import runtime

            llm_client = runtime().build_llm(format_json=True)
        except Exception as exc:
            logger.debug("LLM unavailable for revision verification: %s", exc)
            return None

    prompt = (
        "You are a forensic SEC accounting auditor. Determine whether the filing excerpts below "
        "actually explain why THIS specific financial line item changed between filings.\n\n"
        f"Line item: {label or concept or 'Unknown'} (XBRL concept: {concept or 'N/A'})\n"
        f"Reporting period end: {period_end or 'Unknown'}\n"
        f"Original reported value: {original_value} (filed {original_filing_date or 'unknown'})\n"
        f"Subsequent value: {latest_value} (in {revising_form_type or 'subsequent filing'}, "
        f"filed {revising_filing_date or 'unknown'})\n"
        f"Deterministic preliminary classification: {deterministic_fallback.revision_type} "
        f"({deterministic_fallback.verification_status})\n\n"
        "Filing excerpts:\n"
        f"{excerpts}\n\n"
        "Return ONLY valid JSON with these exact keys:\n"
        "{\n"
        '  "revision_type": "FORMAL_RESTATEMENT" | "PRIOR_PERIOD_ERROR_REVISION" | '
        '"RECLASSIFICATION" | "DISCONTINUED_OPERATIONS" | "ACCOUNTING_CHANGE" | '
        '"SEGMENT_RECAST" | "STOCK_SPLIT" | "COMPARATIVE_CHANGE_UNCONFIRMED",\n'
        '  "verification_status": "CONFIRMED" | "PROBABLE" | "UNVERIFIED",\n'
        '  "evidence_text": "exact short quote (<=300 chars) from the excerpts supporting the '
        'classification, or null if excerpts do not explain this line item"\n'
        "}\n"
        "Rules:\n"
        "- Use CONFIRMED only if the excerpts explicitly mention this line item, statement, or "
        "error/revision covering this period.\n"
        "- Use PROBABLE if the filing has a general reclassification/revision note that plausibly "
        "applies to this line item.\n"
        "- Use COMPARATIVE_CHANGE_UNCONFIRMED + UNVERIFIED if the excerpts are unrelated to this "
        "line item or period.\n"
        "- Never invent quotes not present in the excerpts."
    )

    try:
        raw = llm_client.invoke(prompt)
        if not isinstance(raw, str):
            raw = str(raw)
        parsed = parse_llm_json(raw, fences="regex", object_slice="none")
        if not isinstance(parsed, dict):
            return None
        rtype = str(parsed.get("revision_type") or "").strip().upper()
        vstatus = str(parsed.get("verification_status") or "").strip().upper()
        etext = parsed.get("evidence_text")
        if (
            rtype not in _VALID_REVISION_TYPES
            or vstatus not in _VALID_VERIFICATION_STATUSES
        ):
            return None
        if rtype == NO_CHANGE or rtype == XBRL_MAPPING_DIFFERENCE:
            return None
        clean_text = str(etext).strip()[:360] if etext else None
        # Safety guardrail: never upgrade to CONFIRMED FORMAL_RESTATEMENT without supporting text
        if rtype == FORMAL_RESTATEMENT and vstatus == CONFIRMED and not clean_text:
            vstatus = PROBABLE
        return RevisionEvidence(
            revision_type=rtype,
            verification_status=vstatus,
            evidence_type=(
                EVIDENCE_NONE
                if rtype == COMPARATIVE_CHANGE_UNCONFIRMED
                else (
                    deterministic_fallback.evidence_type
                    if deterministic_fallback.evidence_type != EVIDENCE_NONE
                    else EVIDENCE_LLM_VERIFIED
                )
            ),
            evidence_accession=deterministic_fallback.evidence_accession
            or revising_accession,
            evidence_filing_date=deterministic_fallback.evidence_filing_date
            or revising_filing_date,
            evidence_text=clean_text
            if rtype != COMPARATIVE_CHANGE_UNCONFIRMED
            else None,
            llm_verified=True,
        )
    except Exception as exc:
        logger.debug(
            "LLM revision verification failed (using deterministic fallback): %s",
            exc,
        )
        return None


# ── Main Evidence Waterfall ─────────────────────────────────────────────────


def classify_revision(
    *,
    original_value: Optional[float],
    latest_value: Optional[float],
    original_filing_date: Optional[str] = None,
    revising_form_type: Optional[str] = None,
    revising_accession: Optional[str] = None,
    revising_filing_date: Optional[str] = None,
    item_402_filings: Sequence[Dict[str, str]] = (),
    visible_lines: Sequence[str] = (),
    rendered_tables: Sequence[Dict[str, Any]] = (),
    raw_html_snippet: Optional[str] = None,
    company_cik: Optional[str] = None,
    concept: Optional[str] = None,
    label: Optional[str] = None,
    period_end: Optional[str] = None,
    fiscal_year: Optional[int] = None,
    fetch_8k_body: bool = True,
    sec_html_fetcher: Optional[
        Callable[[str, str, Optional[str]], Optional[str]]
    ] = None,
    enable_llm: bool = False,
    llm_client: Any = None,
    user_agent: Optional[str] = None,
    llm_verify_enabled: bool = True,
    http: Optional[HttpGateway] = None,
) -> RevisionEvidence:
    """Classify a historical value change using the 4-source SEC evidence waterfall
    plus optional 8-K Item 4.02 body verification and targeted LLM line-item confirmation.
    """
    if original_value is not None and latest_value is not None:
        diff = abs(float(latest_value) - float(original_value))
        if diff <= max(abs(float(latest_value)) * 1e-6, 1.0):
            return RevisionEvidence(
                revision_type=NO_CHANGE,
                verification_status=CONFIRMED,
                evidence_type=EVIDENCE_NONE,
            )

    form_upper = str(revising_form_type or "").upper()
    is_amendment = form_upper.endswith("/A")
    orig_fd = str(original_filing_date or "")[:10]
    rev_fd = str(revising_filing_date or "")[:10]

    # ── Source A: Form 8-K Item 4.02 (strongest evidence of Big-R revision) ──
    item_402_excerpt: Optional[str] = None
    # The non-reliance 8-K falls after the original filing. A missing or
    # implausible original date (not before the revision) falls back to the
    # period end (D-152).
    period_fd = str(period_end or "")[:10]
    earliest = orig_fd if orig_fd and (not rev_fd or orig_fd < rev_fd) else period_fd
    for f402 in item_402_filings or ():
        fd402 = str(f402.get("filing_date") or "")[:10]
        if earliest and fd402 and fd402 < earliest:
            continue
        if rev_fd and fd402 and fd402 > rev_fd:
            continue

        body_text = ""
        if fetch_8k_body and (company_cik or sec_html_fetcher is not None):
            html_8k = fetch_sec_filing_html(
                company_cik or "0",
                f402.get("accession_number"),
                f402.get("primary_document"),
                fetcher=sec_html_fetcher,
                user_agent=user_agent,
                http=http,
            )
            if html_8k:
                body_text = extract_item_402_excerpt(html_8k)

        # If we fetched the 8-K body and it does NOT mention the affected fiscal year,
        # skip this 8-K (it belongs to a different reporting period).
        if body_text and not _item_402_matches_period(
            body_text, period_end=period_end, fiscal_year=fiscal_year
        ):
            continue

        item_402_excerpt = body_text or None
        body_lines = body_text.splitlines() if body_text else ()
        quote = _find_matching_line(
            body_lines, _FORMAL_RESTATEMENT_RX
        ) or _find_matching_line(visible_lines, _FORMAL_RESTATEMENT_RX)
        return RevisionEvidence(
            revision_type=FORMAL_RESTATEMENT,
            verification_status=CONFIRMED,
            evidence_type=EVIDENCE_8K_ITEM_4_02,
            evidence_accession=f402.get("accession_number"),
            evidence_filing_date=f402.get("filing_date") or rev_fd or None,
            evidence_text=(
                quote
                or f"Company filed Form {f402.get('form_type', '8-K')} Item 4.02 "
                f"(Non-Reliance on Previously Issued Financial Statements) on "
                f"{f402.get('filing_date') or 'record'}."
            ),
        )

    # ── Source B: Amended filings (10-K/A, 10-Q/A, 20-F/A) ──
    deterministic: Optional[RevisionEvidence] = None
    exact_table_matched = False

    if is_amendment:
        formal_quote = _find_matching_line(visible_lines, _FORMAL_RESTATEMENT_RX)
        err_quote = formal_quote or _find_matching_line(
            visible_lines, _ERROR_REVISION_RX
        )
        adj_tbl = _find_matching_adjustment_table(
            rendered_tables, original_value, latest_value
        )
        if adj_tbl and adj_tbl["matched_exact_row"] == "yes":
            exact_table_matched = True
        if err_quote or exact_table_matched:
            deterministic = RevisionEvidence(
                revision_type=FORMAL_RESTATEMENT,
                verification_status=CONFIRMED,
                evidence_type=EVIDENCE_AMENDMENT,
                evidence_accession=revising_accession,
                evidence_filing_date=rev_fd or None,
                evidence_text=err_quote or (adj_tbl["snippet"] if adj_tbl else None),
            )
        # An amendment that does not say why is no formal restatement (D-152):
        # the notes and recast rules below still apply, else it is unconfirmed.

    # ── Source C: Notes to Financial Statements & Adjustment Tables ──
    if deterministic is None:
        adj_tbl = _find_matching_adjustment_table(
            rendered_tables, original_value, latest_value
        )
        formal_quote = _find_matching_line(visible_lines, _FORMAL_RESTATEMENT_RX)
        error_quote = _find_matching_line(visible_lines, _ERROR_REVISION_RX)
        reclass_quote = _find_matching_line(visible_lines, _RECLASSIFICATION_RX)
        recast = _recast_evidence(
            visible_lines,
            original_value=original_value,
            latest_value=latest_value,
            concept=concept,
            label=label,
            accession=revising_accession,
            filing_date=rev_fd,
        )

        # C1. Exact matching adjustment table ("As Previously Reported" -> "As Revised/Revised")
        if adj_tbl and adj_tbl["matched_exact_row"] == "yes":
            exact_table_matched = True
            if adj_tbl["kind"] == "formal_restatement" or formal_quote:
                rtype = FORMAL_RESTATEMENT
            elif adj_tbl["kind"] == "reclassification" and not error_quote:
                rtype = RECLASSIFICATION
            else:
                rtype = PRIOR_PERIOD_ERROR_REVISION
            deterministic = RevisionEvidence(
                revision_type=rtype,
                verification_status=CONFIRMED,
                evidence_type=EVIDENCE_ADJUSTMENT_TABLE,
                evidence_accession=revising_accession,
                evidence_filing_date=rev_fd or None,
                evidence_text=adj_tbl["snippet"],
            )
        # C2. Explicit formal revision note in comparative filing
        elif formal_quote:
            deterministic = RevisionEvidence(
                revision_type=FORMAL_RESTATEMENT,
                verification_status=PROBABLE if not adj_tbl else CONFIRMED,
                evidence_type=EVIDENCE_FOOTNOTE_DISCLOSURE,
                evidence_accession=revising_accession,
                evidence_filing_date=rev_fd or None,
                evidence_text=formal_quote,
            )
        # C3. Little-r prior-period error correction / revision note
        elif error_quote:
            deterministic = RevisionEvidence(
                revision_type=PRIOR_PERIOD_ERROR_REVISION,
                verification_status=CONFIRMED if adj_tbl else PROBABLE,
                evidence_type=EVIDENCE_FOOTNOTE_DISCLOSURE,
                evidence_accession=revising_accession,
                evidence_filing_date=rev_fd or None,
                evidence_text=error_quote,
            )
        # C3b. Recasts: discontinued operations, accounting change, segments, splits
        elif recast is not None:
            deterministic = recast
        # C4. Reclassification disclosure that names this line (D-150): most
        # filings carry the generic sentence, which alone is no reason.
        elif reclass_quote and _names_line_item(
            visible_lines, _RECLASSIFICATION_RX, concept=concept, label=label
        ):
            deterministic = RevisionEvidence(
                revision_type=RECLASSIFICATION,
                verification_status=CONFIRMED if adj_tbl else PROBABLE,
                evidence_type=EVIDENCE_FOOTNOTE_DISCLOSURE,
                evidence_accession=revising_accession,
                evidence_filing_date=rev_fd or None,
                evidence_text=reclass_quote,
            )

    # ── Source D: 10-K Cover-Page Error Correction Checkbox ──
    if deterministic is None:
        cover_blob = raw_html_snippet or " ".join(
            str(x or "") for x in (visible_lines or [])[:80]
        )
        if cover_blob and _COVER_PAGE_ERROR_FLAG_RX.search(cover_blob):
            if re.search(
                r"(?:[☑☒]|ErrorCorrectionFlag[^>]*>\s*true\b)",
                cover_blob,
                re.IGNORECASE,
            ):
                deterministic = RevisionEvidence(
                    revision_type=PRIOR_PERIOD_ERROR_REVISION,
                    verification_status=PROBABLE,
                    evidence_type=EVIDENCE_COVER_PAGE,
                    evidence_accession=revising_accession,
                    evidence_filing_date=rev_fd or None,
                    evidence_text=(
                        "Form 10-K cover page indicates correction of an error to "
                        "previously issued financial statements."
                    ),
                )

    # ── Default: Unconfirmed Comparative Change ──
    if deterministic is None:
        reclass_note = _find_matching_line(visible_lines, _RECLASSIFICATION_RX)
        if is_amendment:
            note = (
                f"Value changed in amended filing {form_upper} "
                f"({revising_accession or 'accession on file'}); "
                "the amendment does not say why."
            )
        elif reclass_note:
            note = (
                "The filing says prior amounts were reclassified, "
                f"but not this line: {reclass_note}"
            )
        else:
            note = None
        deterministic = RevisionEvidence(
            revision_type=COMPARATIVE_CHANGE_UNCONFIRMED,
            verification_status=UNVERIFIED,
            evidence_type=EVIDENCE_AMENDMENT if is_amendment else EVIDENCE_NONE,
            evidence_accession=revising_accession,
            evidence_filing_date=rev_fd or None,
            evidence_text=note,
        )

    # ── Targeted LLM Line-Item Verification (only when not already exact-table confirmed) ──
    if enable_llm and not exact_table_matched:
        excerpts = _gather_candidate_excerpts(
            visible_lines,
            concept=concept,
            label=label,
            item_402_excerpt=item_402_excerpt,
            rendered_tables=rendered_tables,
        )
        if excerpts:
            llm_result = verify_revision_with_llm(
                concept=concept,
                label=label,
                period_end=period_end,
                original_value=original_value,
                latest_value=latest_value,
                original_filing_date=orig_fd or None,
                revising_form_type=revising_form_type,
                revising_accession=revising_accession,
                revising_filing_date=rev_fd or None,
                excerpts=excerpts,
                deterministic_fallback=deterministic,
                llm_client=llm_client,
                llm_verify_enabled=llm_verify_enabled,
            )
            if llm_result is not None:
                return llm_result

    return deterministic
