"""Normalize node — pure compute, NO database access.

Turns the already-extracted/transformed statement docs on the state into
in-memory ``StatementBundle`` objects (the P1 split's compute half).  Nothing is
written to MongoDB here; persistence is the ``persist`` node's job.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable
from gotham.application.filings.runtime import settings
from gotham.domain.periods.fiscal import cumulative_cashflow_quarter
from gotham.application.sec_sources import sec_sources
from gotham.harness.tracing.hooks import report_call, report_source

logger = logging.getLogger(__name__)

_IX_NONFRACTION_RE = re.compile(r"<\s*ix:nonfraction\b", re.IGNORECASE)
_NO_INLINE_XBRL_REASON = "not verifiable: no inline XBRL"


def _bundles_require_inline_xbrl(bundles: list[Any]) -> bool:
    """Return True when every verifiable numeric item in *bundles* carries an
    XBRL ``fact_id`` (so ``verify_statement_bundle`` requires ``<ix:nonFraction>``
    cells in the filing HTML rather than ``verify_rendered_table_cell``)."""
    entries = [
        entry
        for bundle in bundles
        for item in (getattr(bundle, "concepts", None) or [])
        if isinstance(item, dict)
        for entry in (item, *(item.get("dimensional_facts") or []))
        if isinstance(entry, dict)
        and entry.get("value") is not None
        and not isinstance(entry.get("value"), bool)
        and not entry.get("calculated")
    ]
    return bool(entries) and all(bool(e.get("fact_id")) for e in entries)


def _pascal(label: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", label)
    return "".join(w[:1].upper() + w[1:] for w in words)[:80]


def _norm_label(label: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(label or "").lower()).strip()


def _add_untagged_rows(bundles: list[Any], html_text: str) -> int:
    """Add statement rows the filing shows with a value but did not tag (D-171).

    Each becomes a ``custom:<Label>`` line item with the shown value, dated by
    the context of its column. A row already covered by a line of the bundle
    (same name or label, or a calculated line with the same value) is left out,
    and so is a Q2/Q3 10-Q cash flow row: its number is year-to-date, and the
    quarter is only split from tagged values.
    """
    added = 0
    for bundle in bundles:
        items = [
            i for i in (getattr(bundle, "concepts", None) or []) if isinstance(i, dict)
        ]
        if cumulative_cashflow_quarter(
            getattr(bundle, "statement_type", None),
            getattr(bundle, "form_type", None),
            getattr(bundle, "reporting_period", None),
        ):
            continue
        tagged = [
            (str(i.get("source_concept") or i.get("concept")), str(i["context_id"]))
            for i in items
            if i.get("context_id") and i.get("value") is not None
        ]
        if not tagged:
            continue
        rows = sec_sources().untagged_statement_rows(html_text, tagged)
        by_concept = {str(i.get("concept")): i for i in items}
        labels = {_norm_label(i.get("label")) for i in items}
        calculated_values = {
            round(float(i["value"]), 2)
            for i in items
            if i.get("calculated") and isinstance(i.get("value"), (int, float))
        }
        for row in rows:
            name = _pascal(row["label"])
            concept = f"custom:{name}"
            if (
                not name
                or row.get("value") is None
                or concept in by_concept
                or _norm_label(row["label"]) in labels
                or round(float(row["value"]), 2) in calculated_values
            ):
                continue
            neighbor = by_concept.get(
                str(row.get("after_concept") or "")
            ) or by_concept.get(str(row.get("before_concept") or ""))
            template = neighbor or items[0]
            item = {
                "concept": concept,
                "label": row["label"],
                "value": row["value"],
                "abstract": False,
                "source": "html_untagged_row",
                "fact_id": None,
                "context_id": row.get("context_id"),
                "parent_concept": (neighbor or {}).get("parent_concept"),
                "level": (neighbor or {}).get("level", 1),
                "order": float((neighbor or {}).get("order") or 0) + 0.5,
                "unit": template.get("unit", "USD"),
                "decimals": template.get("decimals"),
                "period": template.get("period"),
                "statement_type": template.get("statement_type"),
                "dimension_concept": False,
                "dimensional_facts": [],
                "comparative_facts": [],
            }
            bundle.concepts.append(item)
            by_concept[concept] = item
            labels.add(_norm_label(row["label"]))
            added += 1
            logger.info(
                "normalize_bundle: %s untagged row %r = %s saved as %s",
                getattr(bundle, "statement_type", None),
                row["label"],
                row["value"],
                concept,
            )
    return added


def _load_html_for_precheck(state: dict) -> str | None:
    html_text = state.get("html_text")
    if isinstance(html_text, str) and html_text.strip():
        return html_text
    accession = state.get("accession_number")
    html_dir = state.get("html_dir")
    if accession and html_dir:
        src = sec_sources()
        path = src.find_local_html(
            str(accession),
            ticker=str(state.get("ticker") or ""),
            html_dir=html_dir,
        )
        if path:
            text = src.read_html_file(path, max_bytes=None)
            if isinstance(text, str) and text.strip():
                return text
    return None


def make_normalize_node(norm_service: Any) -> Callable[[dict], dict]:
    """Build the ``normalize_bundle`` node bound to a normalization service.

    Args:
        norm_service: A ``FinancialNormalizationService`` (or any object
            exposing ``normalize_statement_to_bundle``).
    """

    def normalize_bundle_node(state: dict) -> dict:
        statement_docs = state.get("statement_docs") or []
        filing_doc = state.get("filing_doc") or {}
        company_doc = state.get("company_doc") or {}

        bundles = []
        for statement_doc in statement_docs:
            bundle = norm_service.normalize_statement_to_bundle(
                statement_doc, filing_doc, company_doc
            )
            if bundle is not None:
                bundles.append(bundle)

        if not bundles:
            return {
                **state,
                "status": "failed",
                "error": "normalize_bundle produced no bundles",
            }

        logger.info(
            "normalize_bundle: built %d bundle(s) for CIK %s %s",
            len(bundles),
            state.get("cik"),
            state.get("accession_number") or "",
        )
        sec_pres = state.get("sec_presentation")
        if not sec_pres and statement_docs:
            try:
                sec_pres = sec_sources().build_sec_presentation_snapshot(
                    statement_docs=statement_docs
                )
            except Exception:
                sec_pres = None

        # D-171: untagged statement rows that show a value become line items
        untagged_html = _load_html_for_precheck(state)
        if untagged_html and _IX_NONFRACTION_RE.search(untagged_html):
            try:
                added = _add_untagged_rows(bundles, untagged_html)
            except Exception as exc:  # noqa: BLE001 - never block the filing
                logger.warning("normalize_bundle: untagged-row reading failed: %s", exc)
                added = 0
            if added:
                names = [
                    str(i.get("concept"))
                    for b in bundles
                    for i in (getattr(b, "concepts", None) or [])
                    if isinstance(i, dict) and i.get("source") == "html_untagged_row"
                ]
                report_source(
                    f"{state.get('accession_number')}: {added} untagged row(s) "
                    f"with values added from the HTML: {', '.join(names[:8])}",
                    level=logging.WARNING,
                )

        # D-170: when unverified values are saved, a filing without inline
        # XBRL is processed too (its values are saved unverified)
        no_inline = False
        if _bundles_require_inline_xbrl(bundles):
            html_text = _load_html_for_precheck(state)
            no_inline = bool(html_text) and not _IX_NONFRACTION_RE.search(
                html_text or ""
            )
        if no_inline and getattr(settings(), "SAVE_UNVERIFIED_VALUES", False):
            report_source(
                f"{state.get('accession_number')}: the filing page has no inline "
                "XBRL - values come from XBRL but cannot be matched to tagged "
                "cells; each is checked against the HTML tables and saved "
                "unverified if it does not match",
                level=logging.WARNING,
            )
        elif no_inline:
            logger.info(
                "normalize_bundle: skipping %s — %s",
                state.get("accession_number") or state.get("cik"),
                _NO_INLINE_XBRL_REASON,
            )
            report_call(f"  [skip]  {_NO_INLINE_XBRL_REASON}")
            report_source(
                f"{state.get('accession_number')}: skipped - "
                f"{_NO_INLINE_XBRL_REASON} (SAVE_UNVERIFIED_VALUES=0)",
                level=logging.WARNING,
            )
            return {
                **state,
                "bundles": bundles,
                "sec_presentation": sec_pres,
                "status": "skipped",
                "error": _NO_INLINE_XBRL_REASON,
                "decision": {
                    "action": "skip",
                    "decided_by": "policy",
                    "reason": _NO_INLINE_XBRL_REASON,
                },
            }

        return {
            **state,
            "bundles": bundles,
            "sec_presentation": sec_pres,
            "status": "normalized",
        }

    return normalize_bundle_node
