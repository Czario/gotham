"""What normalization reaches outside itself (D-140).

The composition root installs one :class:`NormalizationRuntime`. The
services build their repositories from it (``DatabaseConnection`` and the
``*Repository`` classes in ``infrastructure/storage/mongo/normalization_repos``
are the adapters), catch the store's duplicate-key error through it and read
their settings from it. Members are looked up at call time.

The SEC filing sources (verification gate, cached HTML) are shared:
``gotham.application.sec_sources``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from gotham.application.runtime import Slot
from gotham.domain.statements.stock_splits import Split


class NormalizationConfig(Protocol):
    """The service settings (``infrastructure.config.normalization.AppConfig``)."""

    #: database settings, handed to ``NormalizationRuntime.connect``
    database: Any


class CompanyLinesRepo(Protocol):
    """``company_lines`` and the rows that carry their ids."""

    def rows(self, cik: str, statement_type: str, cadence: str) -> list[dict]: ...

    def lines(self, cik: str, statement_type: str) -> list[dict]: ...

    def stamp_row(self, cadence: str, row_id: Any, fields: dict) -> bool:
        """Set fields on a row that has no line yet; False when nothing was written."""
        ...

    def save_lines(self, lines: list[dict]) -> None: ...

    def move_row(self, cadence: str, row_id: Any, fields: dict) -> None:
        """Set ``path`` of a row."""
        ...


class MetricLinesRepo(CompanyLinesRepo, Protocol):
    """The lines with their figures, and the metrics they are (D-244)."""

    def figures(self, cik: str, cadence: str) -> list[dict]:
        """The company's own figures, without those of breakdowns."""
        ...

    def all_figures(self, cik: str, cadence: str) -> list[dict]:
        """Every figure of the company, those of breakdowns too."""
        ...

    def save_metrics(self, cik: str, metrics: dict[str, dict]) -> None:
        """Make ``metrics`` the metrics of each line; a line not named has none."""
        ...

    def reviews(self, cik: str) -> list[dict]:
        """The open metric cases of a company (``metric_reviews``, D-245)."""
        ...

    def save_reviews(self, cik: str, reviews: list[dict]) -> None:
        """Make ``reviews`` the open cases of a company; the others are settled."""
        ...


class StockSplitsRepo(Protocol):
    """The share figures of a company and what later stock splits make of them (D-344)."""

    def splits(self, cik: str) -> tuple[Split, ...]: ...

    def share_rows(self, cik: str, cadence: str) -> list[dict]:
        """The rows of the income statement and the balance sheet."""
        ...

    def values(self, cik: str, cadence: str, row_ids: list[Any]) -> list[dict]: ...

    def save(
        self, cadence: str, records: dict[Any, Optional[dict]], *, cik: str
    ) -> None:
        """Set ``split_adjusted`` of each value; ``None`` takes it away."""
        ...

    def save_company_splits(self, cik: str, splits: list[dict]) -> None:
        """Keep the splits on the company, for its page."""
        ...


@dataclass(frozen=True)
class NormalizationRuntime:
    #: opens the normalization database from ``config.database``
    connect: Callable[[Any], Any]
    #: repositories over a connection; concept/value repos take the
    #: collection name as their second argument
    concept_repo: Callable[..., Any]
    value_repo: Callable[..., Any]
    company_repo: Callable[[Any], Any]
    #: the lasting line identities over a database (D-236)
    company_lines: Callable[[Any], MetricLinesRepo]
    #: share figures and stock splits over a database (D-344)
    stock_splits: Callable[[Any], StockSplitsRepo]
    #: what an insert raises on a unique-index conflict
    duplicate_key_error: type[Exception]
    #: SEC ``User-Agent`` for revision evidence fetches (``None``: default)
    sec_user_agent: Callable[[], Optional[str]]
    #: whether revision evidence may ask the LLM
    revision_llm_verify_enabled: Callable[[], bool]
    #: builds the filings text LLM (``format_json`` keyword)
    build_llm: Callable[..., Any]
    #: whether a renamed breakdown member may be matched by the LLM (D-212)
    member_llm_match_enabled: Callable[[], bool]
    #: whether the LLM may suggest a line for an open metric case (D-245)
    metric_llm_suggest_enabled: Callable[[], bool]


RUNTIME: Slot[NormalizationRuntime] = Slot("normalization")


def configure_normalization(rt: NormalizationRuntime) -> None:
    RUNTIME.install(rt)


def runtime() -> NormalizationRuntime:
    return RUNTIME.get()
