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


class NormalizationConfig(Protocol):
    """The service settings (``infrastructure.config.normalization.AppConfig``)."""

    #: database settings, handed to ``NormalizationRuntime.connect``
    database: Any


@dataclass(frozen=True)
class NormalizationRuntime:
    #: opens the normalization database from ``config.database``
    connect: Callable[[Any], Any]
    #: repositories over a connection; concept/value repos take the
    #: collection name as their second argument
    financial_repo: Callable[[Any], Any]
    filing_repo: Callable[[Any], Any]
    concept_repo: Callable[..., Any]
    value_repo: Callable[..., Any]
    company_repo: Callable[[Any], Any]
    #: the processing tracker over (source, target) database settings
    tracker: Callable[[Any, Any], Any]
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


RUNTIME: Slot[NormalizationRuntime] = Slot("normalization")


def configure_normalization(rt: NormalizationRuntime) -> None:
    RUNTIME.install(rt)


def runtime() -> NormalizationRuntime:
    return RUNTIME.get()
