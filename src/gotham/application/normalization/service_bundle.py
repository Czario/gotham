"""``FinancialNormalizationService``: building a statement bundle from extracted data (no database writes) (D-144).

Methods moved verbatim from ``service.py``; the service class there combines
this mixin with the others.
"""

from typing import Dict, Optional

from bson import ObjectId

from gotham.domain.statements.balance_lines import is_period_start_role
from gotham.application.normalization.service_base import (
    _ALWAYS_SKIP_CONTAINS,
    _NON_FIN_NS,
    ServiceMixinBase,
    logger,
)
from gotham.domain.concepts.labels import clean_label, clean_labels_in_item
from gotham.domain.statements.models import (
    StatementBundle,
)


class BundleMixin(ServiceMixinBase):
    """Mixin of ``FinancialNormalizationService``: building a statement bundle from extracted data (no database writes)."""

    # ------------------------------------------------------------------
    # In-memory API — used by the merged scraper pipeline (no source DB)
    # ------------------------------------------------------------------

    def _is_structural_concept(self, concept: str, is_abstract: bool) -> bool:
        """True when *concept* is structural/namespace noise, not a line item.

        Some filings report a zero-value fact for abstract/structural concepts
        (e.g. ``StatementOfFinancialPositionAbstract``), which makes them arrive
        with ``abstract=False`` — the name-pattern checks below catch those
        regardless of the abstract flag.
        """
        if concept.startswith(_NON_FIN_NS):
            return True  # DEI / SRT / country / invest are not financial line items
        if concept.endswith("Axis"):
            return True  # Axis concepts never carry values
        if any(p in concept for p in _ALWAYS_SKIP_CONTAINS):
            return True
        if is_abstract:
            local = concept.split(":")[-1]
            if local.endswith(("Abstract", "Domain")):
                return True
        return False

    # ------------------------------------------------------------------
    # In-memory API — pure compute (no DB) + explicit persist
    # ------------------------------------------------------------------

    def _build_bundle(
        self, statement, filing, company_doc: Optional[dict] = None
    ) -> StatementBundle:
        """PURE: build a ``StatementBundle`` from resolved model objects.

        No database reads or writes happen here.  Cross-company hierarchy
        reference resolution (path/order_key promotion) is deliberately a
        persistence concern — it happens in ``persist_statement_bundle``.
        """
        logger.debug(
            f"Building bundle for {statement.statement_type} / CIK {statement.company_cik}"
        )

        # Clean every label before it can reach the database.  Taxonomy labels
        # carry XBRL presentation tags such as "[Member]" ("Rest Of World
        # [Member]") and redundant "Segment" words; those must never be
        # persisted.  Done in place so hierarchy/source views stay consistent.
        # D-211: an opening-balance line repeats its closing line's tag and
        # carries the closing number; the opening balance is derived instead
        statement.financial_data = [
            _item
            for _item in statement.financial_data
            if _item.get("abstract")
            or not is_period_start_role(_item.get("preferred_label_role"))
        ]
        for _item in statement.financial_data:
            clean_labels_in_item(_item)
            for _fact in _item.get("dimensional_facts") or []:
                clean_labels_in_item(_fact)

        try:
            from gotham.domain.concepts.derived import (
                enrich_statement_with_calculated_concepts,
            )

            statement.financial_data = enrich_statement_with_calculated_concepts(
                statement.financial_data, statement.statement_type
            )
        except Exception as _exc:
            logger.debug("Derived concept enrichment skipped: %s", _exc)

        # PHASE 1 (pure): dimensional concepts + their source facts
        all_dimensional_concepts, dimension_data_map = (
            self._extract_all_dimensional_concepts(statement.financial_data)
        )

        # PHASE 2 (pure): the filing's own hierarchy + concrete-concept filter
        hierarchy_data = self.hierarchy_manager.build_hierarchy_data(
            statement.financial_data
        )

        # Grouping headers: abstract rows that PARENT at least one non-abstract
        # row ("Operating expenses:", "Earnings per share:").  They carry no
        # value but must be persisted as rows, otherwise their children attach
        # to the nearest preceding line item instead (e.g. R&D under Gross
        # Profit).  They are handled SEPARATELY from the concrete concepts so
        # each row is resolved exactly once.
        def _parents_a_concrete_row(candidate: dict) -> bool:
            path = candidate.get("path")
            if not path:
                return False
            return any(
                (not other.get("abstract"))
                and (other.get("path") or "").startswith(f"{path}.")
                for other in hierarchy_data
            )

        def _is_statement_root_header(concept: str) -> bool:
            """Statement-level/table wrappers carry no grouping information.

            ``IncomeStatementAbstract`` / ``StatementTable`` / ``...LineItems``
            only revise the statement type, so they stay out; mid-statement
            groupings (``OperatingExpenses``, ``EarningsPerShareBasicAbstract``)
            are what give nested rows their real parent.
            """
            if concept.startswith(_NON_FIN_NS) or concept.endswith("Axis"):
                return True
            if any(p in concept for p in _ALWAYS_SKIP_CONTAINS):
                return True
            return concept.split(":")[-1].endswith(
                ("Table", "LineItems", "Domain", "Abstract")
            )

        abstract_concepts = [
            item
            for item in hierarchy_data
            if item.get("abstract")
            and _parents_a_concrete_row(item)
            and not _is_statement_root_header(item.get("concept", ""))
        ]
        header_names = {item.get("concept") for item in abstract_concepts}

        concrete_concepts = [
            item
            for item in hierarchy_data
            if item.get("concept") not in header_names
            and not self._is_structural_concept(
                item.get("concept", ""), item.get("abstract", False)
            )
        ]

        # Re-root: if all concrete concepts were nested under a dropped statement root header
        # (e.g. "001.001", "001.002", "001.004.001"), re-root them by stripping the
        # "001." prefix so Revenue starts at "001", Cost at "002", etc., matching
        # reference companies with zero orphans.
        concrete_paths = [
            item.get("path") for item in concrete_concepts if item.get("path")
        ]
        if (
            concrete_paths
            and not any(p == "001" for p in concrete_paths)
            and all(p.startswith("001.") for p in concrete_paths)
        ):
            for item in concrete_concepts:
                if item.get("path", "").startswith("001."):
                    item["path"] = item["path"][4:]
                    item["level"] = max(0, len(item["path"].split(".")) - 1)
                    item["hierarchy_level"] = item["level"]

        logger.info(
            f"Bundle: kept {len(concrete_concepts)} concrete concept(s) and "
            f"{len(abstract_concepts)} grouping header(s), "
            f"skipped {len(hierarchy_data) - len(concrete_concepts) - len(abstract_concepts)} "
            f"abstract/structural"
        )

        dimensional_concepts = []
        for dim_info in all_dimensional_concepts:
            dim_data = dimension_data_map.get(dim_info, {})
            label = None
            dim_details = dim_data.get("dimension_details", {})
            for _ax, _det in dim_details.items():
                if (
                    isinstance(_det, dict)
                    and _det.get("member_qname") == dim_info.concept
                ):
                    label = _det.get("member_label") or _det.get("member_local_name")
                    break
            if not label:
                label = (
                    dim_data.get("fact_label")
                    or dim_data.get("label")
                    or dim_info.concept.split(":")[-1]
                )
            dimensional_concepts.append(
                {
                    "parent_concept": dim_info.parent_concept,
                    "container_concept": dim_data.get("_container_concept"),
                    "segment_type": dim_info.segment_type,
                    "concept": dim_info.concept,
                    "slice_signature": dim_info.signature,
                    "label": clean_label(label),
                    "dimension_data": dim_data,
                }
            )

        # Informational flattened value view.  Persistence re-reads the items
        # (which carry fact_id/decimals/dimensional_facts) for the actual write.
        values = []
        for item in concrete_concepts:
            for period_key, value in self._extract_time_period_values(item).items():
                if value is None:
                    continue
                values.append(
                    {
                        "concept": item.get("concept"),
                        "period_key": period_key,
                        "value": value,
                        "fact_id": item.get("fact_id"),
                        "decimals": item.get("decimals"),
                        "unit": item.get("unit"),
                    }
                )

        comparative_periods: list[dict] = []
        try:
            from gotham.application.normalization.comparative import (
                extract_comparative_period_slices,
            )

            comparative_periods = extract_comparative_period_slices(
                concrete_concepts,
                statement_type=statement.statement_type,
                form_type=filing.form_type,
                primary_reporting_period=statement.reporting_period
                if isinstance(statement.reporting_period, dict)
                else {},
                company_doc=company_doc,
            )
        except Exception as _comp_exc:
            logger.debug("Comparative slice extraction skipped: %s", _comp_exc)

        return StatementBundle(
            company_cik=statement.company_cik,
            statement_type=statement.statement_type,
            form_type=filing.form_type,
            accession_number=filing.accession_number,
            filing_date=filing.filing_date,
            reporting_period=statement.reporting_period,
            created_at=statement.created_at,
            statement_id=statement.id,
            filing_id=filing.id,
            concepts=concrete_concepts,
            abstract_concepts=abstract_concepts,
            dimensional_concepts=dimensional_concepts,
            values=values,
            dimensional_values=[],
            hierarchy=hierarchy_data,
            source_items=list(statement.financial_data),
            company_doc=dict(company_doc or {}),
            comparative_periods=comparative_periods,
        )

    def normalize_statement_to_bundle(
        self,
        statement_doc: dict,
        filing_doc: dict,
        company_doc: dict,
    ) -> Optional[StatementBundle]:
        """PURE: normalize a single statement into an in-memory bundle.

        Primary entry point for the merged scraper pipeline.  Performs NO
        database reads or writes — the bundle is plain data.  The caller
        decides whether/when to persist it via ``persist_statement_bundle``
        (in the agent pipeline, validation and repair run in between).

        Args:
            statement_doc: Raw statement dict as produced by the scraper.  Must
                contain ``cik``, ``statement_type`` and ``data`` (list of
                line-item dicts); ``reporting_period`` (dict) is optional.
            filing_doc: Filing metadata dict.  Must contain ``form_type`` and
                optionally ``accession_number``.
            company_doc: Company master dict (same shape as the ``companies``
                collection).  Written to the target DB on persist if missing.
        """
        from datetime import datetime as _datetime

        from gotham.domain.statements.models import (
            Filing as _Filing,
        )
        from gotham.domain.statements.models import (
            FinancialStatement as _FS,
        )

        filing = _Filing(
            id=filing_doc.get("_id", ObjectId()),
            form_type=filing_doc.get("form_type", filing_doc.get("form", "UNKNOWN")),
            accession_number=filing_doc.get(
                "accession_number", filing_doc.get("accessionNumber")
            ),
            filing_date=filing_doc.get("filing_date", filing_doc.get("filingDate")),
        )

        statement = _FS(
            id=statement_doc.get("_id", ObjectId()),
            company_cik=statement_doc["cik"],
            filing_id=filing.id,
            statement_type=statement_doc["statement_type"],
            reporting_period=statement_doc.get("reporting_period", {}),
            created_at=statement_doc.get("created_at", _datetime.utcnow()),
            financial_data=statement_doc.get(
                "data", statement_doc.get("financial_data", [])
            ),
        )

        return self._build_bundle(statement, filing, company_doc)

    def _extract_period_info_from_item(self, item: dict) -> dict:
        """Extract period information from a financial data item."""
        period_info = {}

        if "period" in item:
            period_info["item_period"] = item["period"]

        if "context_id" in item:
            period_info["context_id"] = item["context_id"]

        if "unit" in item:
            period_info["unit"] = item["unit"]

        return period_info

    def _extract_metadata_from_dimensional_facts(self, item: dict) -> dict:
        """Extract metadata from metadata-only dimensional facts."""
        metadata = {}

        if "dimensional_facts" not in item:
            return metadata

        dimensional_facts = item.get("dimensional_facts", [])
        if not isinstance(dimensional_facts, list):
            return metadata

        for dimension_data in dimensional_facts:
            if not isinstance(dimension_data, dict):
                continue

            # Check if this is a metadata-only fact (no dimensions or value)
            has_dimensions = bool(
                dimension_data.get("dimensions")
                or dimension_data.get("dimension_details")
            )
            has_value = "value" in dimension_data

            if not has_dimensions and not has_value:
                # Extract all metadata from this fact
                for key, value in dimension_data.items():
                    if (
                        key not in ["dimensions", "dimension_details", "value"]
                        and value is not None
                    ):
                        # Use the first occurrence of each metadata field
                        if key not in metadata:
                            metadata[key] = value

        return metadata

    def _normalize_period_key(self, period_key: str) -> str:
        """Normalize period key to extract just the date portion.

        Handles both formats:
        - "2025-03-31" -> "2025-03-31"
        - "2025-03-31 (Q1)" -> "2025-03-31"
        """
        import re

        # Extract just the date part (YYYY-MM-DD) from the key
        match = re.match(r"^(\d{4}-\d{2}-\d{2})", period_key.strip())
        return match.group(1) if match else period_key

    def _extract_time_period_values(self, item: dict) -> Dict[str, float]:
        """Extract time-period values from financial data item - NEW STRUCTURE: single value with period."""
        time_period_values = {}

        # In the new structure, each item has a single 'value' field and a 'period' field
        if "value" in item and item["value"] is not None and "period" in item:
            period = item["period"]
            value = item["value"]

            # Handle different value types
            if isinstance(value, (int, float)):
                # Extract end date from period string (e.g., "2024-12-29 00:00:00 to 2025-03-30 00:00:00")
                period_key = self._extract_period_key_from_period_string(period)
                if period_key:
                    time_period_values[period_key] = float(value)
            elif isinstance(value, str):
                # Try to convert string numbers to float
                try:
                    period_key = self._extract_period_key_from_period_string(period)
                    if period_key:
                        time_period_values[period_key] = float(value)
                except ValueError:
                    logger.debug(
                        f"Skipping non-numeric value for period '{period}': {value}"
                    )

        return time_period_values

    def _extract_period_key_from_period_string(self, period: str) -> str:
        """Extract period key from period string like '2024-12-29 00:00:00 to 2025-03-30 00:00:00'."""
        import re

        # For period ranges, extract the end date
        if " to " in period:
            end_part = period.split(" to ")[1].strip()
            # Extract date part (YYYY-MM-DD) from datetime string
            match = re.match(r"^(\d{4}-\d{2}-\d{2})", end_part)
            if match:
                return match.group(1)

        # For single dates, extract the date part
        match = re.match(r"^(\d{4}-\d{2}-\d{2})", period.strip())
        if match:
            return match.group(1)

        # Fallback: return the original period if no date pattern found
        return period
