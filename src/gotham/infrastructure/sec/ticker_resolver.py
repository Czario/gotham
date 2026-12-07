"""Live SEC ticker ↔ CIK resolver.

Fetches https://www.sec.gov/files/company_tickers.json once per process and
caches the result in module-level dicts.  Callers that previously opened the
local ``tickers.json`` file can use the helpers below as a drop-in replacement.

Usage::

    from gotham.infrastructure.sec.ticker_resolver import resolve_ticker, resolve_cik
    from gotham.infrastructure.sec.ticker_resolver import get_ticker_to_cik, get_cik_to_ticker

    cik = resolve_ticker("AAPL")        # "0000320193"
    ticker = resolve_cik("0000320193")  # "AAPL"

The earnings CLI's company registry (``lookup_by_cik`` / ``lookup_by_ticker``,
formerly ``earnings_agents/registry.py``) is in the second half of this
module. It is a separate lookup with its own rules, kept as it was (C11c,
D-64): a 24-hour disk cache, its own User-Agent, and no MongoDB overrides.
"""

import json
import logging
import threading
import time
from pathlib import Path
from typing import Dict, Optional

import requests

from gotham.infrastructure.config.earnings import HTTP_TIMEOUT
from gotham.infrastructure.sec.edgar import normalize_cik
from gotham.infrastructure.config.settings import sec_user_agent_or

logger = logging.getLogger(__name__)

_SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
_USER_AGENT = "statements@colab.net"

# Module-level in-memory cache (populated on first call)
_ticker_to_cik: Dict[str, str] = {}  # "AAPL" → "0000320193"
_cik_to_ticker: Dict[str, str] = {}  # "0000320193" → "AAPL"
_cik_to_name: Dict[str, str] = {}  # "0000320193" → "Apple Inc."
_loaded = False


_LOAD_LOCK = threading.Lock()


def _load() -> None:
    """Fetch and parse company_tickers.json from SEC (runs once per process).

    CONC-4 (D-106): one thread loads, the others wait, and ``_loaded`` is set
    only after the MongoDB overrides are applied, so no reader ever sees the
    SEC-only map.
    """
    global _loaded
    if _loaded:
        return
    with _LOAD_LOCK:
        if _loaded:
            return
        _loaded = _load_unlocked()


def _load_unlocked() -> bool:
    """Fill the maps; True when either source loaded (as before)."""
    loaded = False
    try:
        from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter

        _global_rate_limiter.acquire()
        response = requests.get(
            _SEC_TICKERS_URL,
            headers={"User-Agent": sec_user_agent_or(_USER_AGENT)},  # KB-23
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()
        for entry in data.values():
            cik_str = str(entry["cik_str"]).zfill(10)
            ticker = entry["ticker"].upper()
            _ticker_to_cik[ticker] = cik_str
            _cik_to_ticker[cik_str] = ticker
            _cik_to_name[cik_str] = entry.get("title", "")
        loaded = True
        logger.debug(f"Loaded {len(_ticker_to_cik):,} ticker mappings from SEC API")
    except Exception as exc:
        logger.error(f"Failed to fetch ticker mappings from SEC API: {exc}")

    # Canonical mappings from local MongoDB `companies` collection take precedence
    # so that tickers configured in our system (e.g. XOM -> 0000034088) always match
    # our stored historical data and backend queries, even if SEC company_tickers.json
    # maps a ticker to a newly formed holding entity CIK.
    try:
        from gotham.infrastructure.config.settings import env_str
        from gotham.infrastructure.storage.mongo.client import get_database

        mongo_uri = env_str("MONGODB_URI", "mongodb://localhost:27017/")
        db_name = env_str("DATABASE_NAME", "normalize_data")
        db = get_database(db_name, uri=mongo_uri, server_selection_timeout_ms=1000)
        for comp in db.companies.find(
            {}, {"cik": 1, "ticker_symbol": 1, "name": 1, "market_info.tickers": 1}
        ):
            cik = comp.get("cik")
            if not cik:
                continue
            cik_str = str(cik).zfill(10)
            ticker = comp.get("ticker_symbol")
            if ticker:
                _ticker_to_cik[ticker.upper()] = cik_str
                _cik_to_ticker[cik_str] = ticker.upper()
            for t in comp.get("market_info", {}).get("tickers", []):
                if t:
                    _ticker_to_cik[t.upper()] = cik_str
            if comp.get("name"):
                _cik_to_name[cik_str] = comp.get("name")
        loaded = True
    except Exception as exc:
        logger.debug(f"Could not load ticker mappings from DB: {exc}")
    return loaded


# ── Public helpers ─────────────────────────────────────────────────────────────


def get_ticker_to_cik() -> Dict[str, str]:
    """Return the full ticker → zero-padded-CIK mapping."""
    _load()
    return _ticker_to_cik


def get_cik_to_ticker() -> Dict[str, str]:
    """Return the full zero-padded-CIK → ticker mapping."""
    _load()
    return _cik_to_ticker


def get_cik_to_name() -> Dict[str, str]:
    """Return the full zero-padded-CIK → company name mapping."""
    _load()
    return _cik_to_name


def resolve_ticker(ticker: str) -> Optional[str]:
    """Return zero-padded 10-digit CIK for *ticker*, or ``None`` if unknown."""
    _load()
    return _ticker_to_cik.get(ticker.upper())


def resolve_cik(cik: str) -> Optional[str]:
    """Return the primary ticker for *cik* (padded or unpadded), or ``None``."""
    _load()
    padded = cik.zfill(10)
    return _cik_to_ticker.get(padded) or _cik_to_ticker.get(cik)


# ── Earnings CLI company registry (was earnings_agents/registry.py) ───────────

_SEC_COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
_SEC_HEADERS = {
    "User-Agent": "earning-agents data-pipeline@truegrids.com",
    "Accept-Encoding": "gzip, deflate",
}
_CACHE_TTL_SECONDS = 86_400  # 24 hours


def _cache_path() -> Path:
    """Return the path to the cached SEC company registry JSON file.

    ``<repo>/data/reference``, where ``earnings_agents/registry.py`` kept it.
    """
    root = Path(__file__).resolve().parents[4]
    ref_dir = root / "data" / "reference"
    ref_dir.mkdir(parents=True, exist_ok=True)
    return ref_dir / "sec_company_tickers.json"


def _is_cache_fresh(path: Path) -> bool:
    """Return True when the cache file exists and is younger than TTL."""
    try:
        return (time.time() - path.stat().st_mtime) < _CACHE_TTL_SECONDS
    except FileNotFoundError:
        return False


def _fetch_from_sec() -> dict:
    """Download the SEC company tickers JSON and return the parsed dict.

    Raises ``requests.RequestException`` on failure.
    """
    logger.info("Fetching SEC company tickers from %s", _SEC_COMPANY_TICKERS_URL)
    from gotham.infrastructure.sec.rate_limiter import _global_rate_limiter

    _global_rate_limiter.acquire()  # KB-27: shared SEC bucket
    resp = requests.get(
        _SEC_COMPANY_TICKERS_URL,
        headers={  # KB-23
            **_SEC_HEADERS,
            "User-Agent": sec_user_agent_or(_SEC_HEADERS["User-Agent"]),
        },
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


# ── In-memory lookup structures built once from the raw SEC data ──────────────
# Protected by _lock so concurrent threads building the index don't race.
_lock = threading.Lock()
_index: dict[str, dict] | None = None  # built on first use


def _build_index() -> dict[str, dict]:
    """Return {ticker→info, cik→info} built from SEC company_tickers.json.

    The returned dict has three top-level keys:

    ``"ticker_to_cik"``
        Maps uppercase ticker → zero-padded 10-digit CIK string.
    ``"cik_to_ticker"``
        Maps zero-padded CIK → uppercase ticker.
    ``"cik_to_company_name"``
        Maps zero-padded CIK → company title from SEC.
    """
    global _index
    if _index is not None:
        return _index

    with _lock:
        if _index is not None:  # double-check inside lock
            return _index

        cache_path = _cache_path()

        # ── Disk cache ──────────────────────────────────────────────────────
        if _is_cache_fresh(cache_path):
            logger.debug("Loading SEC company registry from disk cache")
            with open(cache_path) as fh:
                raw_entries: dict = json.load(fh)
        else:
            raw_entries = _fetch_from_sec()
            # Persist to disk so a cold-start / network failure doesn't
            # block the next run.
            try:
                with open(cache_path, "w") as fh:
                    json.dump(raw_entries, fh)
                logger.debug(
                    "Cached %d SEC company entries to %s",
                    len(raw_entries),
                    cache_path,
                )
            except OSError:
                pass  # best-effort; in-memory index still works

        # ── Build lookup maps ────────────────────────────────────────────────
        ticker_to_cik: dict[str, str] = {}
        cik_to_ticker: dict[str, str] = {}
        cik_to_company_name: dict[str, str] = {}

        for entry in raw_entries.values():
            cik_int: int = entry.get("cik_str", 0)
            ticker: str = (entry.get("ticker") or "").strip().upper()
            title: str = (entry.get("title") or "").strip()
            if not cik_int or not ticker:
                continue
            cik_padded = str(cik_int).zfill(10)

            # When two entries share the same ticker (e.g. old vs new CIK),
            # the last one in iteration wins — SEC data is sorted with newest
            # entries last, so the most recent CIK prevails.
            ticker_to_cik[ticker] = cik_padded
            cik_to_ticker[cik_padded] = ticker
            cik_to_company_name[cik_padded] = title

        _index = {
            "ticker_to_cik": ticker_to_cik,
            "cik_to_ticker": cik_to_ticker,
            "cik_to_company_name": cik_to_company_name,
        }
        logger.info(
            "SEC company registry loaded: %d tickers, %d CIKs",
            len(ticker_to_cik),
            len(cik_to_ticker),
        )
        return _index


def lookup_by_cik(cik: str) -> Optional[dict]:
    """Look up a company by CIK number using the SEC company registry.

    Returns::

        {"cik": "0000320193", "ticker": "AAPL", "company_name": "Apple Inc."}

    or ``None`` if the CIK is not in the SEC registry.
    """
    index = _build_index()
    cik_norm = normalize_cik(cik)
    company_name = index["cik_to_company_name"].get(cik_norm)
    if not company_name:
        logger.warning("CIK %s not found in SEC company registry", cik_norm)
        return None
    ticker = index["cik_to_ticker"].get(cik_norm)
    return {"cik": cik_norm, "ticker": ticker, "company_name": company_name}


def lookup_by_ticker(ticker: str) -> Optional[dict]:
    """Look up a company by ticker symbol using the SEC company registry.

    Returns the same dict shape as :func:`lookup_by_cik`, or ``None``.
    """
    index = _build_index()
    cik = index["ticker_to_cik"].get(ticker.upper())
    if not cik:
        logger.warning("Ticker %s not found in SEC company registry", ticker.upper())
        return None
    company_name = index["cik_to_company_name"].get(cik, ticker.upper())
    return {"cik": cik, "ticker": ticker.upper(), "company_name": company_name}
