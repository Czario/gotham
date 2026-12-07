"""``FinancialNormalizationService``: filing context for restatement decisions: dates, documents, staleness, SEC evidence (D-144).

Methods moved verbatim from ``service.py``; the service class there combines
this mixin with the others.
"""

from datetime import datetime
from typing import Any, Dict, Optional

from gotham.application.normalization.runtime import runtime
from gotham.application.normalization.service_base import (
    ServiceMixinBase,
)


class RestatementContextMixin(ServiceMixinBase):
    """Mixin of ``FinancialNormalizationService``: filing context for restatement decisions: dates, documents, staleness, SEC evidence."""

    def register_filing_dates(self, mapping: Dict[str, str]) -> None:
        """Cache SEC accession_number -> filing_date (YYYY-MM-DD) for hydrating legacy docs."""
        cache = getattr(self, "_accession_filing_dates", None)
        if cache is None:
            cache = {}
            self._accession_filing_dates = cache
        for acc, fd in (mapping or {}).items():
            if acc and fd:
                cache[str(acc).strip()] = str(fd).strip()[:10]

    def register_primary_documents(self, mapping: Dict[str, str]) -> None:
        """Cache SEC accession_number -> primary_document filename for 8-K & legacy HTML verification."""
        cache = getattr(self, "_accession_primary_docs", None)
        if cache is None:
            cache = {}
            self._accession_primary_docs = cache
        for acc, doc in (mapping or {}).items():
            if acc and doc:
                cache[str(acc).strip()] = str(doc).strip()

    def register_item_402_filings(self, cik: str, submissions_filings: Any) -> None:
        """Cache Form 8-K Item 4.02 (Non-Reliance) filings for a company CIK."""
        from gotham.application.normalization.restatements.evidence import (
            extract_item_402_filings,
        )

        cache = getattr(self, "_item_402_by_cik", None)
        if cache is None:
            cache = {}
            self._item_402_by_cik = cache
        cache[str(cik).zfill(10)] = extract_item_402_filings(submissions_filings or [])

    def _is_legacy_stale_extraction(
        self,
        company_cik: str,
        existing_value: Dict[str, Any],
        incoming_value: float,
        incoming_accession: Optional[str],
        item: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """When an incoming verified value differs from a legacy unverified DB row
        (missing ``sec_html_sign``), re-check the original filing's HTML.

        Returns metadata dict if the original filing actually reported ``incoming_value``
        (proving the stored DB value was a stale pre-fix extraction bug, not a revision).
        """
        if not isinstance(existing_value, dict):
            return None
        if existing_value.get("sec_html_sign"):
            return None
        if not item.get("sec_html_sign"):
            return None
        existing_val = existing_value.get("value")
        if existing_val is None:
            return None
        try:
            if abs(float(existing_val) - float(incoming_value)) <= max(
                abs(float(incoming_value)) * 1e-6, 1.0
            ):
                return None
        except (TypeError, ValueError):
            return None

        as_rep = (
            existing_value.get("as_reported")
            if isinstance(existing_value.get("as_reported"), dict)
            else {}
        )
        orig_acc = (
            as_rep.get("accession_number")
            or existing_value.get("accession_number")
            or (existing_value.get("reporting_period") or {}).get("accession_number")
        )
        if not orig_acc or orig_acc == incoming_accession:
            return None

        from gotham.application.normalization.restatements.evidence import (
            XBRL_MAPPING_DIFFERENCE,
            check_original_html_stale_extraction,
            fetch_sec_filing_html,
        )

        pdoc_cache = getattr(self, "_accession_primary_docs", None) or {}
        orig_pdoc = pdoc_cache.get(str(orig_acc).strip())
        fetcher = getattr(self, "_sec_html_fetcher", None)
        orig_html = fetch_sec_filing_html(
            company_cik,
            orig_acc,
            orig_pdoc,
            fetcher=fetcher,
            user_agent=runtime().sec_user_agent(),
            http=getattr(self, "_http", None),
        )
        if not orig_html:
            return None

        is_stale = check_original_html_stale_extraction(
            orig_html,
            stored_original_value=float(existing_val),
            incoming_value=float(incoming_value),
            concept=item.get("concept"),
            label=item.get("label") or item.get("original_label"),
        )
        if not is_stale:
            return None

        return {
            "previous_stale_value": existing_val,
            "healed_value": incoming_value,
            "reason": XBRL_MAPPING_DIFFERENCE,
            "verified_against_accession": orig_acc,
            "verified_by_accession": incoming_accession,
            "healed_at": datetime.utcnow(),
        }

    def _enrich_restated_info_with_evidence(
        self,
        company_cik: str,
        merged: Dict[str, Any],
        filing: Any,
        *,
        concept: Optional[str] = None,
        label: Optional[str] = None,
        reporting_period: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Attach evidence-based revision_type, verification_status, and disclosure quote."""
        restated_info = merged.get("restated_info")
        if not merged.get("is_restated") or not isinstance(restated_info, dict):
            return restated_info
        from gotham.application.normalization.restatements.evidence import (
            classify_revision,
        )

        verifier = getattr(self, "_active_verifier", None)
        visible_lines = (
            getattr(verifier, "_visible_lines", ()) if verifier is not None else ()
        )
        rendered_tables = (
            getattr(verifier, "_tables", ()) if verifier is not None else ()
        )
        item_402 = (getattr(self, "_item_402_by_cik", None) or {}).get(
            str(company_cik).zfill(10), ()
        )
        as_rep = merged.get("as_reported") or {}
        rp = reporting_period or {}
        period_end = rp.get("period_date") or rp.get("end_date")
        fiscal_year = rp.get("fiscal_year")
        evidence = classify_revision(
            original_value=as_rep.get("value", restated_info.get("previous_value")),
            latest_value=merged.get("value"),
            original_filing_date=as_rep.get("filing_date"),
            revising_form_type=restated_info.get("restated_by_form")
            or getattr(filing, "form_type", None),
            revising_accession=restated_info.get("restated_by_accession")
            or getattr(filing, "accession_number", None),
            revising_filing_date=restated_info.get("restated_filing_date")
            or getattr(filing, "filing_date", None),
            item_402_filings=item_402,
            visible_lines=visible_lines,
            rendered_tables=rendered_tables,
            company_cik=company_cik,
            concept=concept,
            label=label,
            period_end=str(period_end) if period_end else None,
            fiscal_year=int(fiscal_year) if fiscal_year is not None else None,
            fetch_8k_body=True,
            sec_html_fetcher=getattr(self, "_sec_html_fetcher", None),
            enable_llm=True,
            llm_client=getattr(self, "_restatement_llm_client", None),
            user_agent=runtime().sec_user_agent(),
            llm_verify_enabled=runtime().restatement_llm_verify_enabled(),
            http=getattr(self, "_http", None),
        )
        return {**restated_info, **evidence.to_dict()}

    def _hydrate_existing_filing_dates(
        self, existing_doc: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Fill missing or mismatched filing_date on a stored doc from authoritative SEC accession dates."""
        cache = getattr(self, "_accession_filing_dates", None)
        if not cache or not isinstance(existing_doc, dict):
            return existing_doc
        doc = dict(existing_doc)
        acc = doc.get("accession_number") or (doc.get("reporting_period") or {}).get(
            "accession_number"
        )
        if acc:
            known = cache.get(str(acc).strip())
            if known and doc.get("filing_date") != known:
                doc["filing_date"] = known
        as_rep = doc.get("as_reported")
        if isinstance(as_rep, dict) and as_rep.get("accession_number"):
            known = cache.get(str(as_rep["accession_number"]).strip())
            if known and as_rep.get("filing_date") != known:
                doc["as_reported"] = {**as_rep, "filing_date": known}
        ri = doc.get("restated_info")
        if isinstance(ri, dict) and ri.get("restated_by_accession"):
            known = cache.get(str(ri["restated_by_accession"]).strip())
            if known and ri.get("restated_filing_date") != known:
                doc["restated_info"] = {**ri, "restated_filing_date": known}
        revs = doc.get("revisions")
        if isinstance(revs, list) and revs:
            new_revs = []
            for r in revs:
                if isinstance(r, dict) and r.get("accession_number"):
                    known = cache.get(str(r["accession_number"]).strip())
                    if known and r.get("filing_date") != known:
                        new_revs.append({**r, "filing_date": known})
                    else:
                        new_revs.append(r)
                else:
                    new_revs.append(r)
            doc["revisions"] = new_revs
        return doc
