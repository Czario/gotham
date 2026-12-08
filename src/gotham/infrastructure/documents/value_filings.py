"""Every stored value keeps its source filing for audit (D-156).

A value cites one or more accessions: the filing it came from, the filing it
was first reported in (``as_reported``) and each filing in its revision
history. After a company is loaded, :func:`ensure_value_filings` stores the
filing for every cited accession that is not stored yet, compressed under
``<SEC_HTML_DOWNLOAD_PATH>/<TICKER>/``: the primary document of a periodic
report as ``<accession>.html.gz``, and the EX-99 exhibits of an 8-K or 6-K as
``<accession>__<document>.html.gz``. Accessions that still cannot be stored
are returned so the caller can report them. Nothing runs when filing
downloads are off (``SEC_NO_DOWNLOAD_HTML``).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable, Optional

from gotham.infrastructure.config.settings import env_str
from gotham.infrastructure.documents import filing_store, mda
from gotham.infrastructure.sec.submissions import readable_gz

logger = logging.getLogger(__name__)

VALUE_COLLECTIONS = (
    "concept_values_annual",
    "concept_values_quarterly",
    "guidance_values",
)
_ACC_FIELDS = (
    "accession_number",
    "as_reported.accession_number",
    "revisions.accession_number",
    "revised_info.revised_by_accession",
)
_ACC_RX = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_EXHIBIT_FORMS = ("8-K", "6-K")


def _cik_variants(cik: str) -> list[str]:
    bare = str(cik).lstrip("0") or "0"
    return sorted({str(cik), bare, bare.zfill(10)})


def value_accessions(db: Any, cik: str) -> set[str]:
    """Every accession the company's stored values cite."""
    out: set[str] = set()
    query = {"cik": {"$in": _cik_variants(cik)}}
    for name in VALUE_COLLECTIONS:
        coll = db[name]
        for field in _ACC_FIELDS:
            for acc in coll.distinct(field, query):
                clean = mda._clean_accession(str(acc or ""))
                if _ACC_RX.match(clean):
                    out.add(clean)
    return out


def is_stored(ticker: str, accession: str, base: Any) -> bool:
    """A readable compressed filing or document exists for the accession."""
    folder = Path(base) / ticker.upper()
    if readable_gz(folder / f"{accession}.html.gz"):
        return True
    return any(readable_gz(p) for p in folder.glob(f"{accession}__*.html.gz"))


def _default_exhibits(cik: str, acc: str) -> list[dict]:
    from gotham.infrastructure.sec.edgar import get_exhibits_for_accession

    return get_exhibits_for_accession(cik, acc)


def _default_fetch(url: str) -> Optional[str]:
    from gotham.infrastructure.sec.edgar import _edgar_get

    resp = _edgar_get(url, timeout=30)
    return resp.text if resp.ok else None


def _store_exhibits(
    cik: str,
    ticker: str,
    acc: str,
    exhibits_for: Callable[[str, str], list[dict]],
    fetch: Callable[[str], Optional[str]],
) -> None:
    for ex in exhibits_for(cik, acc) or []:
        url = ex.get("url")
        if not url:
            continue
        text = filing_store.load_document(ticker, acc, url) or fetch(url)
        if text:
            filing_store.store_document(ticker, acc, url, text)


def ensure_value_filings(
    db: Any,
    sec_client: Any,
    cik: str,
    ticker: str,
    *,
    exhibits_for: Optional[Callable[[str, str], list[dict]]] = None,
    fetch: Optional[Callable[[str], Optional[str]]] = None,
) -> dict[str, Any]:
    """Store the filing of every accession the company's values cite."""
    result: dict[str, Any] = {
        "checked": 0,
        "already_stored": 0,
        "stored": 0,
        "missing": [],
    }
    if env_str("SEC_NO_DOWNLOAD_HTML", ""):
        return result
    base = mda.resolve_html_dir(None)
    if not base or not ticker:
        return result
    exhibits_for = exhibits_for or _default_exhibits
    fetch = fetch or _default_fetch
    accessions = sorted(value_accessions(db, cik))
    result["checked"] = len(accessions)
    todo = [a for a in accessions if not is_stored(ticker, a, base)]
    result["already_stored"] = len(accessions) - len(todo)
    if not todo:
        return result

    index: dict[str, dict] = {}
    try:
        for entry in sec_client.submission_index(cik) or []:
            if entry.get("accession"):
                index[str(entry["accession"])] = entry
    except Exception as exc:  # noqa: BLE001 - fall back to the primary document
        logger.warning("Submission index unavailable for %s: %s", ticker, exc)

    for acc in todo:
        entry = index.get(acc, {})
        form = str(entry.get("form") or "").upper()
        try:
            if form.startswith(_EXHIBIT_FORMS):
                _store_exhibits(cik, ticker, acc, exhibits_for, fetch)
            if not is_stored(ticker, acc, base):
                sec_client.download_html_filing(
                    cik,
                    acc,
                    entry.get("filingDate") or "2010-01-01",
                    str(base),
                    ticker,
                    reload=False,
                )
        except Exception as exc:  # noqa: BLE001 - reported below as missing
            logger.warning("Storing filing %s for %s failed: %s", acc, ticker, exc)
        if is_stored(ticker, acc, base):
            result["stored"] += 1
        else:
            result["missing"].append(acc)
    if result["missing"]:
        logger.warning(
            "%s: %d cited filing(s) could not be stored: %s",
            ticker,
            len(result["missing"]),
            ", ".join(result["missing"][:10]),
        )
    return result
