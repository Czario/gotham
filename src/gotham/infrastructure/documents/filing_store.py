"""Keep every SEC document a pipeline reads, compressed, for audit (D-155).

Documents sit next to the XBRL filings as
``<SEC_HTML_DOWNLOAD_PATH>/<TICKER>/<accession>__<document>.html.gz``, so the
admin audit views find them by accession. A stored document is read back
instead of downloaded again and is never overwritten. Nothing is stored when
filing downloads are off (``SEC_NO_DOWNLOAD_HTML``).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

from gotham.infrastructure.documents import mda
from gotham.infrastructure.sec.submissions import readable_gz, write_compressed_filing


def _document_path(
    ticker: Optional[str], accession: Optional[str], url: str
) -> Optional[Path]:
    acc = mda._clean_accession(accession or "")
    base = mda.resolve_html_dir(None)
    if not ticker or not acc or not base:
        return None
    stem = Path(unquote(urlparse(url).path)).stem or "document"
    name = re.sub(r"[^A-Za-z0-9._-]", "_", stem)[:120]
    return Path(base) / ticker.upper() / f"{acc}__{name}.html.gz"


def load_document(
    ticker: Optional[str], accession: Optional[str], url: str
) -> Optional[str]:
    """The stored copy of a document, or None."""
    path = _document_path(ticker, accession, url)
    if path is None or not readable_gz(path):
        return None
    return mda.read_html_file(path, max_bytes=None)


def store_document(
    ticker: Optional[str], accession: Optional[str], url: str, text: str
) -> None:
    """Store a document compressed unless a copy is already stored."""
    path = _document_path(ticker, accession, url)
    if path is None or not text or readable_gz(path):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    write_compressed_filing(path, text)
