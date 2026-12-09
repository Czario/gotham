"""What the filings pipeline reaches outside itself (D-140).

Installed by ``gotham.interface.composition.install_runtime``; members are
read at call time. SEC filing sources (verification gate, local HTML,
presentation tree) are shared with normalization: ``application/sec_sources``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from gotham.application.ports import DocumentDatabase
from gotham.application.runtime import Slot


class FilingsSettings(Protocol):
    """The filings settings the pipeline reads (a config module satisfies it)."""

    STRICT_ACCURACY: bool
    SAVE_UNVERIFIED_VALUES: bool
    AGENT_DECISION_ENABLED: bool
    GUIDANCE_ENABLED: bool


class FilingsGuidanceStore(Protocol):
    upsert_guidance_records: Callable[..., Any]
    score_guidance_for_cik: Callable[..., Any]


@dataclass(frozen=True)
class FilingsRuntime:
    settings: FilingsSettings
    guidance: FilingsGuidanceStore
    #: the filings database (``None`` when it cannot be reached)
    database: Callable[[], Optional[DocumentDatabase]]
    #: the SEC submissions client (``SecGateway``-shaped)
    sec_client: Callable[[], Any]
    #: the XBRL financial-statement processor
    statement_processor: Callable[[], Any]


RUNTIME: Slot[FilingsRuntime] = Slot("filings")


def configure_filings(rt: FilingsRuntime) -> None:
    RUNTIME.install(rt)


def runtime() -> FilingsRuntime:
    return RUNTIME.get()


def settings() -> FilingsSettings:
    return RUNTIME.get().settings
