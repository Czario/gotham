"""The ``SecSources`` adapter (D-140): the SEC HTML gate, local filing HTML
and the XBRL presentation tree. Each method looks its function up on the
module at call time."""

from __future__ import annotations

from typing import Any

from gotham.infrastructure.documents import mda
from gotham.infrastructure.verification import sec_html_gate
from gotham.infrastructure.xbrl import presentation, untagged_rows


class SecFilingSources:
    def sign_verifier(self, *args: Any, **kwargs: Any) -> Any:
        return sec_html_gate.SecHtmlSignVerifier(*args, **kwargs)

    def verify_statement_bundle(
        self, bundle: Any, verifier: Any, *, keep_unverified: bool | None = None
    ) -> dict[str, Any]:
        if keep_unverified is None:
            keep_unverified = self.save_unverified_values()
        return sec_html_gate.verify_statement_bundle(
            bundle, verifier, keep_unverified=keep_unverified
        )

    def save_unverified_values(self) -> bool:
        from gotham.infrastructure.config import filings

        return bool(getattr(filings, "SAVE_UNVERIFIED_VALUES", False))

    def untagged_statement_rows(
        self, html: str, tagged: list[tuple[str, str]]
    ) -> list[dict[str, Any]]:
        return untagged_rows.find_untagged_statement_rows(html, tagged)

    def unavailable_verifier(self, reason: str) -> Any:
        return sec_html_gate.UnavailableHtmlVerifier(reason)

    def render_filing_dom_snapshot(self, html: str) -> dict[str, Any]:
        return sec_html_gate.render_filing_dom_snapshot(html)

    def resolve_html_dir(self, *args: Any, **kwargs: Any) -> Any:
        return mda.resolve_html_dir(*args, **kwargs)

    def find_local_html(self, *args: Any, **kwargs: Any) -> Any:
        return mda.find_local_html(*args, **kwargs)

    def read_html_file(self, *args: Any, **kwargs: Any) -> Any:
        return mda.read_html_file(*args, **kwargs)

    def build_sec_presentation_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        return presentation.build_sec_presentation_snapshot(*args, **kwargs)

    def parse_rendered_sec_html_tables(self, *args: Any, **kwargs: Any) -> Any:
        return presentation.parse_rendered_sec_html_tables(*args, **kwargs)

    def format_sec_presentation_tree(self, *args: Any, **kwargs: Any) -> str:
        return presentation.format_sec_presentation_tree(*args, **kwargs)
