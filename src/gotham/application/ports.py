"""Application-layer ports (``typing.Protocol`` interfaces).

Application code reaches storage, external SEC/document gateways, verification,
and observability only through these protocols. Concrete adapters live in
``gotham.infrastructure`` and are wired in ``gotham.interface.composition``.

Naming convention (AGENTS.md):
- Storage adapters: ``*Repo``
- External data adapters: ``*Gateway``
- Other external capabilities: ``*Port`` (plus ``ValueVerifier`` for the
  mandatory SEC inline-XBRL verification gate)

Stage 3 (S3.14) introduces the protocols without wiring them yet; Stage 4
migrates application callers onto them one concern at a time.
"""

from __future__ import annotations

from typing import (
    Any,
    ContextManager,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    runtime_checkable,
)


@runtime_checkable
class CompanyRepo(Protocol):
    """Persistence for company metadata and CIK/ticker records."""

    def get_by_cik(self, cik: str) -> Optional[dict[str, Any]]: ...

    def upsert_company(self, doc: Mapping[str, Any]) -> Any: ...


@runtime_checkable
class FilingRepo(Protocol):
    """Persistence for SEC filing metadata records."""

    def get_by_accession(self, accession_number: str) -> Optional[dict[str, Any]]: ...

    def upsert_filing(self, doc: Mapping[str, Any]) -> Any: ...


@runtime_checkable
class ValueRepo(Protocol):
    """Persistence for normalized financial statement concept values."""

    def find_values(
        self, query: Mapping[str, Any], *, limit: int = 0
    ) -> list[dict[str, Any]]: ...

    def upsert_values(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        hard_replace: bool = False,
    ) -> int: ...


@runtime_checkable
class GuidanceRepo(Protocol):
    """Persistence for forward-looking guidance extracted from filings/releases."""

    def save_guidance(
        self,
        *,
        cik: str,
        accession_number: str,
        records: Sequence[Mapping[str, Any]],
    ) -> int: ...


@runtime_checkable
class MemoryRepo(Protocol):
    """Persistence for per-company agent learnings."""

    def load_memory(self, cik: str) -> Optional[dict[str, Any]]: ...

    def save_memory(self, cik: str, doc: Mapping[str, Any]) -> None: ...


@runtime_checkable
class RunReportRepo(Protocol):
    """Persistence for structured ingestion/pipeline run reports."""

    def save_report(self, report: Mapping[str, Any]) -> Any: ...


@runtime_checkable
class SecGateway(Protocol):
    """External gateway for SEC EDGAR submissions, filings, and companyfacts."""

    def fetch_submissions(self, cik: str) -> dict[str, Any]: ...

    def fetch_filing_text(self, url: str) -> str: ...


@runtime_checkable
class HttpGateway(Protocol):
    """Plain HTTP GET and JS page rendering (F2, D-137).

    ``get`` returns a response with ``status_code``, ``text``, ``content`` and
    ``json()``; extra keyword arguments (e.g. ``allow_redirects``) pass
    through. SEC URLs share the process-wide SEC rate limit (KB-27).
    """

    def get(
        self,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 30,
        **kwargs: Any,
    ) -> Any: ...

    def render_page(self, url: str) -> str: ...


@runtime_checkable
class DocumentGateway(Protocol):
    """External gateway for fetching and parsing HTML/PDF IR documents."""

    def fetch(self, url: str) -> bytes: ...

    def extract_text(self, raw: bytes, *, content_type: str = "") -> str: ...


@runtime_checkable
class ValueVerifier(Protocol):
    """Mandatory SEC inline-XBRL sign/value verification gate (AGENTS.md)."""

    def verify(
        self,
        *,
        html_path: str,
        facts: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]: ...


@runtime_checkable
class QueuePort(Protocol):
    """Distributed job queue interface (Redis)."""

    def enqueue(self, queue_name: str, payload: Mapping[str, Any]) -> str: ...

    def dequeue(
        self, queue_name: str, *, timeout_s: int = 0
    ) -> Optional[dict[str, Any]]: ...


@runtime_checkable
class ProgressPort(Protocol):
    """Progress and status reporting sink for workers and CLIs."""

    def emit(self, event: str, payload: Mapping[str, Any]) -> None: ...


class CompanyLock(Protocol):
    """One company's write phases run one at a time, across processes (CONC-1a).

    ``hold(key)`` blocks until the lock is held, or raises
    ``LockUnavailableError`` when another job keeps it past the wait.
    """

    def hold(self, key: str) -> ContextManager[None]: ...


class DocumentCollection(Protocol):
    """One collection of a document database (the subset the pipelines use)."""

    def find(self, *args: Any, **kwargs: Any) -> Any: ...

    def find_one(self, *args: Any, **kwargs: Any) -> Any: ...

    def distinct(self, key: str, *args: Any, **kwargs: Any) -> list[Any]: ...

    def aggregate(self, pipeline: Sequence[Any], *args: Any, **kwargs: Any) -> Any: ...

    def update_one(self, *args: Any, **kwargs: Any) -> Any: ...

    def update_many(self, *args: Any, **kwargs: Any) -> Any: ...

    def insert_one(self, *args: Any, **kwargs: Any) -> Any: ...

    def delete_many(self, *args: Any, **kwargs: Any) -> Any: ...

    def bulk_write(self, requests: Sequence[Any], *args: Any, **kwargs: Any) -> Any: ...

    def count_documents(self, *args: Any, **kwargs: Any) -> int: ...


class DocumentDatabase(Protocol):
    """A document database: collections by name (D-140).

    Application code that queries stored documents gets one of these from its
    runtime; the Mongo adapter is the configured database.
    """

    def __getitem__(self, name: str) -> DocumentCollection: ...
