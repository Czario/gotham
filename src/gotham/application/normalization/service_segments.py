"""``FinancialNormalizationService``: which segment each dimensional fact belongs to, and the no-fact-loss check (D-144).

Methods moved verbatim from ``service.py``; the service class there combines
this mixin with the others.
"""

from typing import Any, Dict, Set

from gotham.domain.concepts.dimension_axes import real_axes
from gotham.domain.concepts.row_identity import dimension_signature as _dim_sig
from gotham.application.normalization.service_base import (
    DimensionalConceptInfo,
    ServiceMixinBase,
    logger,
)


class SegmentMixin(ServiceMixinBase):
    """Mixin of ``FinancialNormalizationService``: which segment each dimensional fact belongs to, and the no-fact-loss check."""

    def _validate_no_fact_loss(
        self,
        item: dict,
        processed_dimensional_count: int,
        processed_metadata_count: int,
    ) -> None:
        """Validate that no dimensional facts are being lost during processing."""
        if "dimensional_facts" not in item:
            return

        dimensional_facts = item.get("dimensional_facts", [])
        if not isinstance(dimensional_facts, list):
            return

        total_facts = len(dimensional_facts)
        total_processed = processed_dimensional_count + processed_metadata_count

        if total_processed < total_facts:
            lost_count = total_facts - total_processed
            logger.warning(
                f"POTENTIAL DATA LOSS: {lost_count} dimensional facts may have been lost for concept {item.get('concept', 'unknown')}. "
                f"Total: {total_facts}, Processed: {total_processed} (dimensional: {processed_dimensional_count}, metadata: {processed_metadata_count})"
            )
        elif total_processed == total_facts:
            logger.debug(
                f"All {total_facts} dimensional facts processed for concept {item.get('concept', 'unknown')} "
                f"(dimensional: {processed_dimensional_count}, metadata: {processed_metadata_count})"
            )

    def _extract_all_dimensional_concepts(
        self, financial_data: list
    ) -> tuple[
        Set[DimensionalConceptInfo], Dict[DimensionalConceptInfo, Dict[str, Any]]
    ]:
        """Extract all dimensional concepts from financial data, regardless of values."""
        dimensional_concepts = set()
        dimension_data_map = {}

        for item in financial_data:
            if "dimensional_facts" not in item:
                continue

            dimensional_facts = item["dimensional_facts"]
            if not isinstance(dimensional_facts, list):
                continue

            for dimension_data in dimensional_facts:
                if not isinstance(dimension_data, dict):
                    continue

                # Skip metadata-only dimensional facts (like {"decimals": "-6"})
                has_dimensions = bool(
                    dimension_data.get("dimensions")
                    or dimension_data.get("dimension_details")
                )
                if not has_dimensions:
                    logger.debug(
                        f"Skipping metadata-only dimensional fact during concept extraction: {dimension_data}"
                    )
                    continue

                try:
                    # Extract dimensional concept info
                    segment_type, concept = self._determine_segment_info(dimension_data)

                    # Skip if we couldn't determine meaningful segment info
                    if segment_type == "unknown" and concept == "unknown":
                        logger.debug(
                            f"Skipping dimensional fact with unknown segment info during concept extraction: {dimension_data}"
                        )
                        continue

                    # CRITICAL FIX: Use concept_name from dimensional fact itself as the true parent
                    # This ensures dimensional concepts are assigned to their semantically correct parent,
                    # not just whatever array they happen to be stored in
                    true_parent_concept = dimension_data.get(
                        "concept_name", item["concept"]
                    )

                    # Log when we find a mismatch (indicates potential data quality issue)
                    if true_parent_concept != item["concept"]:
                        logger.debug(
                            f"Dimensional fact parent mismatch: array container='{item['concept']}', "
                            f"concept_name='{true_parent_concept}' - using concept_name as true parent"
                        )

                    dimension_data["_container_concept"] = item["concept"]
                    dim_info = DimensionalConceptInfo(
                        parent_concept=true_parent_concept,  # Use the explicit parent from concept_name
                        segment_type=segment_type,
                        concept=concept,
                        signature=_dim_sig(
                            dimension_data.get("dimensions"),
                            dimension_data.get("dimension_details"),
                        ),
                    )
                    dimensional_concepts.add(dim_info)
                    dimension_data_map[dim_info] = dimension_data
                except Exception as e:
                    logger.warning(
                        f"Error extracting dimensional concept from {dimension_data}: {e}"
                    )
                    continue

        logger.info(
            f"Extracted {len(dimensional_concepts)} unique dimensional concepts from financial data"
        )
        return dimensional_concepts, dimension_data_map

    def _determine_segment_info(self, dimension_data: dict) -> tuple[str, str]:
        """Determine segment type and identifier from dimensional data."""
        # Get dimensions and dimension_details from the new structure
        dimensions = dimension_data.get("dimensions", {})
        dimension_details = dimension_data.get("dimension_details", {})

        # If no dimensions, fall back to legacy structure
        if not dimensions:
            return self._determine_segment_info_legacy(dimension_data)

        # Helper function to get qualified member name from dimension_details
        def get_qualified_member_name(axis_name: str, member_name: str) -> str:
            """Get the qualified member name from dimension_details, fallback to member_name."""
            if axis_name in dimension_details:
                details = dimension_details[axis_name]
                member_qname = details.get("member_qname")
                if member_qname:
                    return member_qname
            return member_name

        # Filter out metadata axes to get meaningful dimensions
        meaningful_dimensions = {
            k: v for k, v in dimensions.items() if k != "explicitMember"
        }

        # A fact on a wrapper axis (consolidation items ...) plus another axis is a
        # breakdown by that other axis: the wrapper member must not become its name.
        _real = real_axes(dimensions)
        if _real and len(_real) < len(meaningful_dimensions):
            meaningful_dimensions = {
                k: v for k, v in meaningful_dimensions.items() if k in _real
            }

        # Skip aggregate/total-segment members that duplicate the consolidated value.
        # e.g. xyz:ReportableSegmentMember, srt:OperatingSegmentsMember (alone),
        # AllSegmentsMember.  These are "we only have one segment" or "sum of all segments"
        # declarations that equal the parent line-item value exactly.
        # Reconciling/elimination members (MaterialReconcilingItemsMember, EliminationsMember)
        # are internal accounting adjustments, not real segment breakdowns.
        _AGGREGATE_MEMBER_SUFFIXES = (
            "reportablesegmentmember",  # *ReportableSegmentMember - total of all reportable segs
            "reportablesegmentsmember",  # plural variant
            "allsegmentsmember",  # *AllSegmentsMember - all segments combined
            "operatingsegmentsmember",  # srt:OperatingSegmentsMember when used as sole member
            "materialsreconcilingitemsmember",  # srt:MaterialReconcilingItemsMember
            "materialreconcilingitemsmember",
            "eliminationsmember",  # srt:EliminationsMember
            "intersegmenteliminationmember",  # us-gaap:IntersegmentEliminationMember
            "intersubsegmenteliminationsmember",
        )
        all_member_values = [
            v for v in meaningful_dimensions.values() if isinstance(v, str)
        ]
        if all_member_values and all(
            any(v.lower().endswith(sfx) for sfx in _AGGREGATE_MEMBER_SUFFIXES)
            for v in all_member_values
        ):
            return "unknown", "unknown"

        # Prioritized mapping of axis types based on actual data patterns
        segment_type = None
        concept = None
        primary_axis = None
        primary_member = None

        # Priority 1: Product/Service segments (most specific operational breakdown)
        for axis_name, member_name in meaningful_dimensions.items():
            axis_lower = axis_name.lower()
            if "product" in axis_lower or "service" in axis_lower:
                segment_type = "product_service"
                concept = get_qualified_member_name(axis_name, member_name)
                primary_axis = axis_name
                primary_member = concept
                break

        # Priority 2: Cash/Securities/Investment schedule breakdowns
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if (
                    (
                        "scheduleof" in axis_lower
                        and ("cash" in axis_lower or "securities" in axis_lower)
                    )
                    or "investmenttype" in axis_lower
                    or "fairvaluebyfairvaluehierarchylevel" in axis_lower
                ):
                    if "investmenttype" in axis_lower:
                        segment_type = "investment_type"
                    elif "fairvalue" in axis_lower:
                        segment_type = "fair_value_level"
                    else:
                        segment_type = "cash_securities_schedule"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 3: Geographic segments
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "statementgeographical" in axis_lower or "geographic" in axis_lower:
                    segment_type = "geographic_segment"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 4: Business segments (container segments)
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "statementbusinesssegments" in axis_lower:
                    segment_type = "business_segment"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 5: Equity/Comprehensive income components
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "statementequitycomponents" in axis_lower:
                    segment_type = "equity_component"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break
                elif "reclassificationoutofaccumulated" in axis_lower:
                    segment_type = "comprehensive_income"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 6: Derivative/Risk instruments
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "derivativeinstrumentrisk" in axis_lower:
                    segment_type = "derivative_risk"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 7: Nature of expense
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "natureofexpense" in axis_lower:
                    segment_type = "expense_nature"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 8: Typed date dimensions
        if not segment_type:
            import re as _re

            _DATE_RE = _re.compile(r"^\d{4}-\d{2}-\d{2}$")
            for axis_name, member_name in meaningful_dimensions.items():
                if _DATE_RE.match(str(member_name)):
                    axis_lower = axis_name.lower()
                    if (
                        "revenueremainingperformanceobligation" in axis_lower
                        or "performanceobligation" in axis_lower
                    ):
                        segment_type = "performance_obligation"
                        concept = f"us-gaap:RevenueRemainingPerformanceObligation_{member_name}"
                    else:
                        axis_clean = axis_name.replace("Axis", "").lower()
                        segment_type = (
                            f"typed_date_{axis_clean}" if axis_clean else "typed_date"
                        )
                        concept = (
                            f"{axis_clean}_{member_name}" if axis_clean else member_name
                        )
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 9: Consolidation segments
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "consolidationitems" in axis_lower:
                    segment_type = "consolidation"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Fallback: use a deterministic primary dimension and derive a descriptive
        # segment type from its axis.
        def _primary_dimension_key(axis_name: str) -> tuple:
            lowered = str(axis_name).lower()
            return (
                0 if "product" in lowered or "service" in lowered else 1,
                0
                if "cash" in lowered or "securit" in lowered or "investment" in lowered
                else 1,
                0 if "geograph" in lowered else 1,
                0 if "segment" in lowered else 1,
                lowered,
            )

        if not segment_type and meaningful_dimensions:
            first_axis, first_member = sorted(
                meaningful_dimensions.items(),
                key=lambda kv: _primary_dimension_key(kv[0]),
            )[0]

            # Create segment type from axis name
            axis_clean = first_axis.replace("Axis", "").lower()
            for prefix in ["statementof", "scheduleof", "us_gaap_", "usgaap"]:
                axis_clean = axis_clean.replace(prefix, "")

            segment_type = axis_clean if axis_clean else "dimensional"
            concept = get_qualified_member_name(first_axis, first_member)
            primary_axis = first_axis
            primary_member = concept

        # Never synthesize composite concepts with '_' (e.g. 'A_B').
        # Concepts must remain clean, authentic single XBRL members.
        # The full multi-dimensional slice is preserved in dimension_signature.

        # Don't clean up concept name - preserve the qualified names with namespaces
        # The qualified names are needed to match existing dimensional concepts in the database

        # Ensure we have valid values
        if not segment_type:
            segment_type = "unknown"
        if not concept:
            concept = "unknown"

        # Legacy fallback for old structure compatibility
        if segment_type == "unknown":
            return self._determine_segment_info_legacy(dimension_data)

        return str(segment_type), str(concept)

    def _determine_segment_info_legacy(self, dimension_data: dict) -> tuple[str, str]:
        """Handle legacy dimension data structure."""
        segment_type = "unknown"
        concept = "unknown"

        if "consolidation_id" in dimension_data or "segment_id" in dimension_data:
            segment_type = "business"
            concept = (
                dimension_data.get("consolidation_id")
                or dimension_data.get("segment_id")
                or "unknown"
            )
        elif "product_id" in dimension_data:
            segment_type = "product_service"
            concept = dimension_data["product_id"] or "unknown"
        elif dimension_data.get("segment_type") and "concept" in dimension_data:
            segment_type = dimension_data["segment_type"]
            concept = dimension_data["concept"]
        elif dimension_data.get("segment_type"):
            segment_type = dimension_data["segment_type"]
            concept = dimension_data.get("concept", "unknown")

        return str(segment_type), str(concept)
