"""What the earnings pipeline reaches outside itself (D-140).

The composition root installs one :class:`EarningsRuntime`
(``gotham.interface.composition.install_runtime``); pipeline code calls
:func:`runtime` when it needs a setting, a store, the model or a document.
Every member is read at call time, so the installed adapters can be swapped
(tests, a different store) without touching pipeline code.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from gotham.application.ports import DocumentDatabase
from gotham.application.runtime import Slot


class EarningsSettings(Protocol):
    """The earnings settings the pipeline reads (a config module satisfies it)."""

    LLM_PROVIDER: str
    INDEX_LLM_PROVIDER: str
    INDEX_LLM_MODEL: str
    PERIOD_LLM_PROVIDER: str
    PERIOD_LLM_MODEL: str
    TARGET_STATEMENTS: list[str]
    EXTRACTION_MAX_CHARS: int
    DEACCUMULATE_YTD_CASHFLOW: bool
    FETCH_EXHIBIT_MAX_CHARS: int
    FETCH_TOTAL_MAX_CHARS: int
    STRICT_ACCURACY: bool
    MEMORY_ENABLED: bool
    PROMPT_HISTORY_PERIODS: int
    CALCULATE_Q4_AFTER_ANNUAL: bool
    Q4_ALLOW_INCOMPLETE: bool
    GUIDANCE_ENABLED: bool
    GUIDANCE_MAX_RECORDS: int


class EarningsValueStore(Protocol):
    """Reads and writes of companies, concepts and values (``ValueRepo``)."""

    get_company_by_ticker: Callable[..., Any]
    get_statement_concepts: Callable[..., Any]
    get_recently_valued_concept_ids: Callable[..., Any]
    bootstrap_quarterly_concepts_from_annual: Callable[..., Any]
    fiscal_period_exists: Callable[..., Any]
    official_filing_period_exists: Callable[..., Any]
    upsert_concept_values: Callable[..., Any]
    #: name of the values collection of a detected period
    values_collection: Callable[[Any], str]
    #: the normalize database, for the pipeline's own reads
    normalize_database: Callable[[], DocumentDatabase]


class EarningsGuidanceStore(Protocol):
    """Writes and scoring of earnings guidance (``GuidanceRepo``)."""

    upsert_guidance_records: Callable[..., Any]
    score_guidance_for_cik: Callable[..., Any]


class EarningsDocuments(Protocol):
    """Fetching filing documents (``DocumentGateway``)."""

    @property
    def MIN_CONTENT_CHARS(self) -> int:  # noqa: N802 — shortest real document
        ...

    get: Callable[..., Any]
    get_binary: Callable[..., Any]
    is_sec_url: Callable[[str], bool]
    strip_sgml_wrapper: Callable[[str], str]
    fetch_binary: Callable[..., Any]
    fetch_binary_curl: Callable[..., Any]
    fetch_page_js: Callable[..., Any]
    #: the stored copy of an SEC document ``(ticker, accession, url)``, or None
    load_stored: Callable[..., Optional[str]]
    #: keep an SEC document compressed for audit ``(ticker, accession, url, text)``
    store: Callable[..., None]


@dataclass(frozen=True)
class EarningsRuntime:
    settings: EarningsSettings
    values: EarningsValueStore
    guidance: EarningsGuidanceStore
    documents: EarningsDocuments
    #: builds the earnings text LLM (``format_json``, ``max_retries``,
    #: ``provider``, ``model`` keywords)
    build_llm: Callable[..., Any]


RUNTIME: Slot[EarningsRuntime] = Slot("earnings")


def configure_earnings(rt: EarningsRuntime) -> None:
    """Install the earnings runtime (called by the composition root)."""
    RUNTIME.install(rt)


def runtime() -> EarningsRuntime:
    return RUNTIME.get()


def settings() -> EarningsSettings:
    return RUNTIME.get().settings


def database() -> DocumentDatabase:
    """The normalize database."""
    return RUNTIME.get().values.normalize_database()
