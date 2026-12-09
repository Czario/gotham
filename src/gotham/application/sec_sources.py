"""What every pipeline reads from SEC filings, behind one port (D-140).

Filings, normalization and revision code verify values against the
rendered SEC HTML, read the locally downloaded filing HTML and use the XBRL
presentation tree. The composition root installs the adapter
(``infrastructure/verification/sec_sources.py``); code here calls
:func:`sec_sources` at the point of use.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Protocol

from gotham.application.runtime import Slot


class SecSources(Protocol):
    """Adapters keep their own signatures; see the infrastructure modules."""

    # ── SEC HTML verification gate (``verification/sec_html_gate.py``) ──
    def sign_verifier(self, *args: Any, **kwargs: Any) -> Any:
        """A sign verifier over one filing's rendered SEC HTML."""
        ...

    def verify_statement_bundle(
        self, bundle: Any, verifier: Any, *, keep_unverified: bool | None = None
    ) -> dict[str, Any]:
        """Apply the source-cell sign to verified values; withhold the rest,
        or with ``keep_unverified`` keep them marked unverified (D-170).
        ``None``: the ``SAVE_UNVERIFIED_VALUES`` setting decides."""
        ...

    def save_unverified_values(self) -> bool:
        """The ``SAVE_UNVERIFIED_VALUES`` setting (D-170)."""
        ...

    def unavailable_verifier(self, reason: str) -> Any:
        """A verifier whose every check fails with *reason* (no usable HTML)."""
        ...

    def render_filing_dom_snapshot(self, html: str) -> dict[str, Any]: ...

    def untagged_statement_rows(
        self, html: str, tagged: list[tuple[str, str]]
    ) -> list[dict[str, Any]]:
        """Statement rows shown with a number but not tagged (D-171)."""
        ...

    # ── locally downloaded filing HTML (``documents/mda.py``) ───────────
    def resolve_html_dir(self, *args: Any, **kwargs: Any) -> Any: ...

    def find_local_html(self, *args: Any, **kwargs: Any) -> Optional[Path]: ...

    def read_html_file(self, *args: Any, **kwargs: Any) -> Optional[str]: ...

    # ── XBRL presentation (``xbrl/presentation.py``) ────────────────────
    def build_sec_presentation_snapshot(self, *args: Any, **kwargs: Any) -> Any: ...

    def parse_rendered_sec_html_tables(self, *args: Any, **kwargs: Any) -> Any: ...

    def format_sec_presentation_tree(self, *args: Any, **kwargs: Any) -> str: ...


RUNTIME: Slot[SecSources] = Slot("SEC sources")


def configure_sec_sources(sources: SecSources) -> None:
    RUNTIME.install(sources)


def sec_sources() -> SecSources:
    return RUNTIME.get()
