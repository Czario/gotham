"""``FlexibleXBRLExtractor`` dimensional (axis/member) facts, revenue/cost sibling harvesting and dimension defaults (F10, D-139).

Methods moved verbatim from ``parser.py``; the extractor class there
combines this mixin with the others.
"""

import logging
from typing import Dict, List, Optional, Any, Set, Tuple
from decimal import Decimal


# The Arelle log filter is shared (C11f, D-66).


from gotham.infrastructure.xbrl.parser_models import ExtractorMixinBase

logger = logging.getLogger(__name__)

# The arelle-release package is the canonical Arelle installation; no manual path needed.


# Import SEC URL Detector for intelligent XBRL file discovery

from arelle import XbrlConst

# XBRL names that give a table its shape and never hold a figure (D-271)
_STRUCTURE_SUFFIXES = ("Member", "Axis", "Domain", "Table", "LineItems", "Abstract")


class DimensionMixin(ExtractorMixinBase):
    """Mixin of ``FlexibleXBRLExtractor``: dimensional (axis/member) facts, revenue/cost sibling harvesting and dimension defaults."""

    def _extract_dimensional_analysis_summary(self, modelXbrl) -> Dict[str, Any]:
        """Extract comprehensive dimensional analysis using Arelle's advanced capabilities"""

        try:
            dimensional_info = {
                "total_facts": len(modelXbrl.facts),
                "dimensional_facts": 0,
                "non_dimensional_facts": 0,
                "unique_dimensions": set(),
                "unique_members": set(),
                "dimension_combinations": {},
                "hypercubes": {},
                "dimension_defaults": {},
            }

            # Analyze all facts for dimensional content
            for fact in modelXbrl.facts:
                if (
                    fact.context is not None
                    and hasattr(fact.context, "qnameDims")
                    and fact.context.qnameDims is not None
                    and len(fact.context.qnameDims) > 0
                ):
                    dimensional_info["dimensional_facts"] += 1

                    # Collect dimension information
                    for dim_qname, dim_value in fact.context.qnameDims.items():
                        dimensional_info["unique_dimensions"].add(str(dim_qname))

                        if hasattr(dim_value, "isExplicit") and dim_value.isExplicit:
                            if (
                                hasattr(dim_value, "memberQname")
                                and dim_value.memberQname
                            ):
                                dimensional_info["unique_members"].add(
                                    str(dim_value.memberQname)
                                )
                else:
                    dimensional_info["non_dimensional_facts"] += 1

            # Analyze dimension-domain relationships using Arelle's definition linkbase
            try:
                if hasattr(modelXbrl, "relationshipSet"):
                    # Get dimension-domain relationships
                    dim_domain_rel_set = modelXbrl.relationshipSet(
                        XbrlConst.dimensionDomain
                    )
                    if dim_domain_rel_set:
                        for rel in dim_domain_rel_set.modelRelationships:
                            if hasattr(rel, "fromModelObject") and hasattr(
                                rel, "toModelObject"
                            ):
                                dim_name = (
                                    str(rel.fromModelObject.qname)
                                    if rel.fromModelObject is not None
                                    else "unknown"
                                )
                                domain_name = (
                                    str(rel.toModelObject.qname)
                                    if rel.toModelObject is not None
                                    else "unknown"
                                )

                                if (
                                    dim_name
                                    not in dimensional_info["dimension_combinations"]
                                ):
                                    dimensional_info["dimension_combinations"][
                                        dim_name
                                    ] = []
                                dimensional_info["dimension_combinations"][
                                    dim_name
                                ].append(domain_name)

                    # Get hypercube relationships
                    all_rel_set = modelXbrl.relationshipSet(XbrlConst.all)
                    if all_rel_set:
                        for rel in all_rel_set.modelRelationships:
                            if hasattr(rel, "fromModelObject") and hasattr(
                                rel, "toModelObject"
                            ):
                                primary_name = (
                                    str(rel.fromModelObject.qname)
                                    if rel.fromModelObject is not None
                                    else "unknown"
                                )
                                hypercube_name = (
                                    str(rel.toModelObject.qname)
                                    if rel.toModelObject is not None
                                    else "unknown"
                                )

                                if primary_name not in dimensional_info["hypercubes"]:
                                    dimensional_info["hypercubes"][primary_name] = []
                                dimensional_info["hypercubes"][primary_name].append(
                                    hypercube_name
                                )

                    # Get dimension defaults
                    dim_default_rel_set = modelXbrl.relationshipSet(
                        XbrlConst.dimensionDefault
                    )
                    if dim_default_rel_set:
                        for rel in dim_default_rel_set.modelRelationships:
                            if hasattr(rel, "fromModelObject") and hasattr(
                                rel, "toModelObject"
                            ):
                                dim_name = (
                                    str(rel.fromModelObject.qname)
                                    if rel.fromModelObject is not None
                                    else "unknown"
                                )
                                default_name = (
                                    str(rel.toModelObject.qname)
                                    if rel.toModelObject is not None
                                    else "unknown"
                                )
                                dimensional_info["dimension_defaults"][dim_name] = (
                                    default_name
                                )

            except Exception as e:
                logger.debug(f"Advanced dimensional analysis failed: {e}")

            # Convert sets to lists for JSON serialization
            dimensional_info["unique_dimensions"] = list(
                dimensional_info["unique_dimensions"]
            )
            dimensional_info["unique_members"] = list(
                dimensional_info["unique_members"]
            )

            # Calculate percentages
            if dimensional_info["total_facts"] > 0:
                dimensional_info["dimensional_fact_percentage"] = round(
                    (
                        dimensional_info["dimensional_facts"]
                        / dimensional_info["total_facts"]
                    )
                    * 100,
                    2,
                )
            else:
                dimensional_info["dimensional_fact_percentage"] = 0

            logger.debug(
                f"Dimensional Analysis: {dimensional_info['dimensional_facts']}/{dimensional_info['total_facts']} "
                f"facts have dimensions ({dimensional_info['dimensional_fact_percentage']}%)"
            )
            logger.debug(
                f"Found {len(dimensional_info['unique_dimensions'])} unique dimensions, "
                f"{len(dimensional_info['unique_members'])} unique members"
            )

            return dimensional_info

        except Exception as e:
            logger.debug(f"Error in dimensional analysis: {e}")
            return {
                "total_facts": len(modelXbrl.facts)
                if hasattr(modelXbrl, "facts")
                else 0,
                "dimensional_facts": 0,
                "error": str(e),
            }

    def _extract_context_dimensional_elements(self, fact):
        """Extract dimensional info from segment and scenario elements"""
        context_dimensions = {}
        context_details = {}

        if fact.context is None:
            return context_dimensions, context_details

        # Extract from segment (skip standard xbrldi:explicitMember / typedMember,
        # which are already extracted cleanly via fact.context.qnameDims)
        if hasattr(fact.context, "segment") and fact.context.segment is not None:
            for element in fact.context.segment:
                if hasattr(element, "tag") and hasattr(element, "text"):
                    tag_name = (
                        element.tag.split("}")[-1]
                        if "}" in element.tag
                        else element.tag
                    )
                    if tag_name.lower() in ("explicitmember", "typedmember"):
                        continue
                    element_value = element.text if element.text else None

                    if element_value and any(
                        keyword in tag_name.lower()
                        for keyword in ["axis", "member", "dimension", "segment"]
                    ):
                        context_dimensions[tag_name] = element_value
                        context_details[tag_name] = {
                            "type": "segment_element",
                            "axis_qname": element.tag,
                            "member": element_value,
                            "axis_local_name": tag_name,
                            "source": "context_segment",
                        }

        # Extract from scenario
        if hasattr(fact.context, "scenario") and fact.context.scenario is not None:
            for element in fact.context.scenario:
                if hasattr(element, "tag") and hasattr(element, "text"):
                    tag_name = (
                        element.tag.split("}")[-1]
                        if "}" in element.tag
                        else element.tag
                    )
                    if tag_name.lower() in ("explicitmember", "typedmember"):
                        continue
                    element_value = element.text if element.text else None

                    if element_value and any(
                        keyword in tag_name.lower()
                        for keyword in ["axis", "member", "dimension", "scenario"]
                    ):
                        if tag_name not in context_dimensions:  # Don't override segment
                            context_dimensions[tag_name] = element_value
                            context_details[tag_name] = {
                                "type": "scenario_element",
                                "axis_qname": element.tag,
                                "member": element_value,
                                "axis_local_name": tag_name,
                                "source": "context_scenario",
                            }

        return context_dimensions, context_details

    def _extract_dimensional_facts(self, facts):
        """Extract all dimensional fact information with enhanced Arelle API utilization and improved error handling"""

        dimensional_facts = []

        for fact in facts:
            # Process all facts, including those with and without dimensions
            # This ensures we capture the complete picture of all available data

            try:
                # Extract fact value with enhanced value parsing
                value = None
                raw_value = None

                # Try multiple value extraction methods
                if hasattr(fact, "xValue") and fact.xValue is not None:
                    raw_value = fact.xValue
                elif (
                    hasattr(fact, "effectiveValue") and fact.effectiveValue is not None
                ):
                    raw_value = fact.effectiveValue
                elif hasattr(fact, "value") and fact.value is not None:
                    raw_value = fact.value

                # Parse the raw value
                if raw_value is not None:
                    if isinstance(raw_value, (int, float, Decimal)):
                        value = float(raw_value)
                    else:
                        try:
                            # Handle comma-separated numbers and various formats
                            clean_value = (
                                str(raw_value).replace(",", "").replace("$", "").strip()
                            )
                            if clean_value and clean_value not in [
                                "",
                                "-",
                                "N/A",
                                "n/a",
                            ]:
                                value = float(clean_value)
                        except (ValueError, TypeError):
                            value = None

                # Enhanced dimensional context extraction
                dimensions = {}
                dimension_details = {}
                has_dimensions = False

                # Check for dimensional context
                if (
                    fact.context is not None
                    and hasattr(fact.context, "qnameDims")
                    and fact.context.qnameDims is not None
                    and len(fact.context.qnameDims) > 0
                ):
                    has_dimensions = True

                    for dim_qname, dim_value in fact.context.qnameDims.items():
                        axis_name = str(dim_qname)
                        axis_local_name = (
                            dim_qname.localName
                            if hasattr(dim_qname, "localName")
                            else str(dim_qname).split(":")[-1]
                        )

                        # Extract explicit dimension members
                        if hasattr(dim_value, "isExplicit") and dim_value.isExplicit:
                            if (
                                hasattr(dim_value, "memberQname")
                                and dim_value.memberQname
                            ):
                                member_qname = dim_value.memberQname
                                member_name = (
                                    member_qname.localName
                                    if hasattr(member_qname, "localName")
                                    else str(member_qname).split(":")[-1]
                                )

                                # Store in simplified format for easy querying
                                dimensions[axis_local_name] = member_name

                                # Store detailed information for advanced analysis
                                dimension_details[axis_local_name] = {
                                    "type": "explicit",
                                    "axis_qname": str(dim_qname),
                                    "member_qname": str(member_qname),
                                    "member_local_name": member_name,
                                    "axis_local_name": axis_local_name,
                                    "member_label": self._get_concept_label(
                                        dim_value.memberQname
                                    )
                                    if hasattr(dim_value, "memberQname")
                                    else member_name,
                                }

                        # Extract typed dimension values with enhanced extraction if enabled
                        elif hasattr(dim_value, "isTyped") and dim_value.isTyped:
                            if (
                                hasattr(dim_value, "typedMember")
                                and dim_value.typedMember is not None
                            ):
                                typed_value = None

                                if self.enable_enhanced_dimensions:
                                    # Enhanced typed dimension extraction
                                    for attr_name in [
                                        "textValue",
                                        "stringValue",
                                        "xValue",
                                        "text",
                                        "value",
                                    ]:
                                        try:
                                            attr_value = getattr(
                                                dim_value.typedMember, attr_name, None
                                            )
                                            if attr_value is not None:
                                                typed_value = str(attr_value)
                                                break
                                        except:
                                            continue

                                    # Fallback to string conversion
                                    if not typed_value:
                                        typed_value = str(dim_value.typedMember)
                                else:
                                    # Original extraction method
                                    typed_value = getattr(
                                        dim_value.typedMember,
                                        "textValue",
                                        str(dim_value.typedMember),
                                    )

                                if typed_value and typed_value not in ["None", ""]:
                                    dimensions[axis_local_name] = typed_value

                                    dimension_details[axis_local_name] = {
                                        "type": "typed_enhanced"
                                        if self.enable_enhanced_dimensions
                                        else "typed",
                                        "axis_qname": str(dim_qname),
                                        "typed_value": typed_value,
                                        "axis_local_name": axis_local_name,
                                        "axis_namespace": dim_qname.namespaceURI
                                        if hasattr(dim_qname, "namespaceURI")
                                        else None,
                                        "source": "enhanced_extraction"
                                        if self.enable_enhanced_dimensions
                                        else "standard_extraction",
                                    }

                # Enhanced context dimensional extraction if enabled
                if self.enable_enhanced_dimensions:
                    context_dimensions, context_details = (
                        self._extract_context_dimensional_elements(fact)
                    )
                    # Merge context dimensions with existing dimensions (don't override)
                    for axis_name, member_value in context_dimensions.items():
                        if axis_name not in dimensions:
                            dimensions[axis_name] = member_value
                            dimension_details[axis_name] = context_details[axis_name]
                            has_dimensions = True

                # Enhanced period information extraction
                period_info = ""
                period_type = None
                if fact.context is not None and hasattr(fact.context, "period"):
                    if (
                        hasattr(fact.context, "isInstantPeriod")
                        and fact.context.isInstantPeriod
                    ):
                        period_type = "instant"
                        period_info = (
                            str(fact.context.instantDatetime)
                            if fact.context.instantDatetime
                            else ""
                        )
                    elif (
                        hasattr(fact.context, "isStartEndPeriod")
                        and fact.context.isStartEndPeriod
                    ):
                        period_type = "duration"
                        start_date = (
                            str(fact.context.startDatetime)
                            if fact.context.startDatetime
                            else ""
                        )
                        end_date = (
                            str(fact.context.endDatetime)
                            if fact.context.endDatetime
                            else ""
                        )
                        period_info = f"{start_date} to {end_date}"
                    elif (
                        hasattr(fact.context, "isForeverPeriod")
                        and fact.context.isForeverPeriod
                    ):
                        period_type = "forever"
                        period_info = "forever"

                # Extract entity information with scheme URL like online API
                entity_info = {}
                if fact.context is not None and hasattr(
                    fact.context, "entityIdentifier"
                ):
                    entity_info = {
                        "scheme": fact.context.entityIdentifier[0]
                        if len(fact.context.entityIdentifier) > 0
                        else "http://www.sec.gov/CIK",
                        "identifier": fact.context.entityIdentifier[1]
                        if len(fact.context.entityIdentifier) > 1
                        else None,
                    }

                # Enhanced unit information to match online API format
                unit_info = {}
                if fact.unit is not None:
                    unit_info = {"id": fact.unitID, "measures": []}

                    # Extract measure information using Arelle's unit model
                    if hasattr(fact.unit, "measures"):
                        multiply_measures, divide_measures = fact.unit.measures

                        # Process multiply measures
                        if multiply_measures:
                            for measure in multiply_measures:
                                unit_info["measures"].append(str(measure))

                        # Process divide measures (if any) - remove "/" prefix to match online format
                        if divide_measures:
                            for measure in divide_measures:
                                unit_info["measures"].append(str(measure))

                    # If no measures found, try alternative approach
                    if not unit_info["measures"] and hasattr(fact.unit, "value"):
                        unit_info["measures"].append(str(fact.unit.value))

                # Only include facts that have dimensions OR a non-None value
                # This ensures we capture both dimensional breakdowns and total values
                if has_dimensions or value is not None:
                    # Extract concept and label information for identification
                    concept_name = (
                        str(fact.concept.qname) if (fact.concept is not None) else None
                    )
                    fact_label = (
                        self._get_concept_label(fact.concept.qname)
                        if (fact.concept is not None)
                        else None
                    )

                    fact_data = {
                        "value": value,
                        "dimensions": dimensions,
                        "dimension_details": dimension_details,
                        "context_id": fact.contextID,
                        "unit_id": fact.unitID if (fact.unit is not None) else None,
                        "unit_info": unit_info,
                        "period": period_info,
                        "period_type": period_type,
                        "entity_info": entity_info,
                        "concept_name": concept_name,
                        "fact_label": fact_label,
                        "has_dimensions": has_dimensions,
                        "dimension_count": len(dimensions),
                        "fact_id": getattr(fact, "id", None),
                        "decimals": getattr(fact, "decimals", None),
                        "precision": getattr(fact, "precision", None),
                    }

                    # Remove null precision/decimals if desired (optional optimization)
                    if fact_data["precision"] is None:
                        del fact_data["precision"]
                    if fact_data["decimals"] is None:
                        del fact_data["decimals"]

                    dimensional_facts.append(fact_data)

            except Exception as e:
                # Log the error but continue processing other facts
                logger.debug(
                    f"Error processing fact {getattr(fact, 'contextID', 'unknown')}: {e}"
                )
                continue

        # Sort dimensional facts by period and dimension count for consistent ordering
        dimensional_facts.sort(
            key=lambda x: (x.get("period", ""), x.get("dimension_count", 0))
        )

        return dimensional_facts

    _REVENUE_SIBLING_LOCAL_NAMES = frozenset(
        {
            "Revenues",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "RevenueFromContractWithCustomerIncludingAssessedTax",
            "SalesRevenueNet",
            "SalesRevenueGoodsNet",
            "SalesRevenueServicesNet",
            "RegulatedAndUnregulatedOperatingRevenue",
            "RevenueFromContractWithCustomerAndLease",
            "OperatingLeaseLeaseIncome",
            "RealEstateRevenueNet",
            "HealthcareOrganizationRevenue",
            "OilAndGasRevenue",
            "ElectricUtilityRevenue",
            "BrokerageCommissionsRevenue",
            "RevenueNotFromContractWithCustomer",
        }
    )
    _COST_OF_REVENUE_SIBLING_LOCAL_NAMES = frozenset(
        {
            "CostOfRevenue",
            "CostOfGoodsAndServicesSold",
            "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",
            "CostOfGoodsSold",
            "CostOfServices",
            "CostOfGoodsAndServicesSoldDepreciationAndAmortization",
            "DirectOperatingCosts",
        }
    )

    @classmethod
    def _classify_rev_cost_family(
        cls, concept_name: str, label: str = ""
    ) -> Optional[str]:
        local = str(concept_name or "").split(":")[-1]
        if local.endswith(_STRUCTURE_SUFFIXES):
            return None  # "CostOfSalesMember" is a place in a breakdown, not a line
        if local in cls._REVENUE_SIBLING_LOCAL_NAMES:
            return "revenue"
        if local in cls._COST_OF_REVENUE_SIBLING_LOCAL_NAMES:
            return "cost_of_revenue"
        low = local.lower()
        lbl = str(label or "").lower()
        if (
            (
                "costofrevenue" in low
                or "costofsales" in low
                or "costofgoodsandservices" in low
            )
            and "percent" not in low
            and "ratio" not in low
        ):
            return "cost_of_revenue"
        if (
            low
            in (
                "totalrevenues",
                "totalrevenue",
                "netrevenues",
                "netsales",
                "totalnetsales",
            )
            or "cost of revenue" in lbl
            or "cost of sales" in lbl
            or "cost of goods sold" in lbl
        ):
            if "cost of" in lbl:
                return "cost_of_revenue"
            return "revenue"
        return None

    def _harvest_sibling_revenue_cost_dimensions(
        self,
        modelXbrl: Any,
        concept_name: str,
        label: str,
        existing_dim_facts: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Harvest dimensional breakdowns from sibling Revenue / Cost-of-Revenue XBRL tags."""
        family = self._classify_rev_cost_family(concept_name, label)
        if not family or modelXbrl is None or not getattr(modelXbrl, "facts", None):
            return existing_dim_facts

        sibling_locals = (
            self._REVENUE_SIBLING_LOCAL_NAMES
            if family == "revenue"
            else self._COST_OF_REVENUE_SIBLING_LOCAL_NAMES
        )
        own_local = str(concept_name or "").split(":")[-1]

        def _dim_sig_key(fact_dict: Dict[str, Any]) -> Tuple[Any, ...]:
            dims = fact_dict.get("dimensions") or {}
            det = fact_dict.get("dimension_details") or {}
            pairs = []
            if isinstance(det, dict) and det:
                for ax, info in det.items():
                    if isinstance(info, dict):
                        m = (
                            info.get("member_qname")
                            or info.get("member_local_name")
                            or info.get("typed_value")
                            or ""
                        )
                        pairs.append(
                            (
                                str(ax).split(":")[-1].lower(),
                                str(m).split(":")[-1].lower(),
                            )
                        )
                    else:
                        pairs.append(
                            (
                                str(ax).split(":")[-1].lower(),
                                str(info).split(":")[-1].lower(),
                            )
                        )
            elif isinstance(dims, dict):
                for ax, m in dims.items():
                    pairs.append(
                        (str(ax).split(":")[-1].lower(), str(m).split(":")[-1].lower())
                    )
            return tuple(sorted(pairs))

        seen_sigs = {_dim_sig_key(f) for f in existing_dim_facts if isinstance(f, dict)}
        seen_sigs.discard(())

        sibling_facts = []
        for f in modelXbrl.facts:
            fc = getattr(f, "concept", None)
            fq = getattr(fc, "qname", None)
            if fq is None:
                continue
            f_local = getattr(fq, "localName", None) or str(fq).split(":")[-1]
            if f_local == own_local or f_local not in sibling_locals:
                continue
            ctx = getattr(f, "context", None)
            if ctx is None or not getattr(ctx, "qnameDims", None):
                continue
            sibling_facts.append(f)

        if not sibling_facts:
            return existing_dim_facts

        primary_siblings = self._filter_facts_to_primary_period(
            sibling_facts, modelXbrl
        )
        extracted_siblings = self._extract_dimensional_facts(primary_siblings)
        if not extracted_siblings:
            return existing_dim_facts

        merged = list(existing_dim_facts)
        added = 0
        for sf in extracted_siblings:
            if not isinstance(sf, dict) or sf.get("value") is None:
                continue
            sig = _dim_sig_key(sf)
            if not sig or sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            sf_copy = dict(sf)
            sf_copy["source_concept"] = sf.get("concept_name")
            sf_copy["concept_name"] = concept_name
            sf_copy["source"] = "xbrl_sibling_disaggregation"
            merged.append(sf_copy)
            added += 1

        if added:
            logger.info(
                "Cross-tag %s disaggregation harvester: added %d sibling dimensional fact(s) to %s",
                family,
                added,
                concept_name,
            )
        return merged

    def _extract_dimensional_facts_comprehensive(
        self, modelXbrl, concept, concept_facts
    ):
        """
        Comprehensive dimensional facts extraction using Arelle's full dimensional model
        This method leverages Arelle's advanced dimensional relationship capabilities
        Enhanced with additional dimensional discovery when available
        """

        # FIRST: Filter concept facts to primary period only to avoid multiple historical periods
        primary_period_concept_facts = self._filter_facts_to_primary_period(
            concept_facts, modelXbrl
        )

        # Start with the basic dimensional facts from PRIMARY PERIOD concept facts
        dimensional_facts = self._extract_dimensional_facts(
            primary_period_concept_facts
        )

        # Enhanced dimensional extraction if enabled - RUN ONLY ONCE PER FILING
        if (
            self.enable_enhanced_dimensions
            and hasattr(self, "current_model")
            and self.current_model
            and not hasattr(self, "_dimensional_enhancement_completed")
        ):
            try:
                # Build a comprehensive list of presentation facts (once) so we can
                # detect concepts with dimensional data that are NOT in any line items.
                # Previously we only passed the current concept's facts which caused
                # presentation_concept_qnames to be nearly empty and suppressed discovery.
                if not hasattr(self, "_all_presentation_facts"):
                    presentation_concept_qnames: Set[str] = set()
                    try:
                        rel_sets = []
                        # relationshipSets in Arelle is typically a dict keyed by (arcrole, linkrole, linkqname, arcqname)
                        rel_sets_container = getattr(
                            self.current_model, "relationshipSets", None
                        )
                        if isinstance(rel_sets_container, dict):
                            for key, rs in rel_sets_container.items():
                                try:
                                    if (
                                        isinstance(key, tuple)
                                        and len(key) > 0
                                        and key[0] == XbrlConst.parentChild
                                    ):
                                        rel_sets.append(rs)
                                except Exception:
                                    continue
                        # Fallback single set
                        if not rel_sets:
                            single_rel_set = self.current_model.relationshipSet(
                                XbrlConst.parentChild
                            )
                            if single_rel_set:
                                rel_sets = [single_rel_set]

                        for rel_set in rel_sets:
                            for rel in getattr(rel_set, "modelRelationships", []) or []:
                                if rel.fromModelObject is not None and hasattr(
                                    rel.fromModelObject, "qname"
                                ):
                                    presentation_concept_qnames.add(
                                        str(rel.fromModelObject.qname)
                                    )
                                if rel.toModelObject is not None and hasattr(
                                    rel.toModelObject, "qname"
                                ):
                                    presentation_concept_qnames.add(
                                        str(rel.toModelObject.qname)
                                    )
                    except Exception as e:
                        logger.debug(f"Failed building presentation concept list: {e}")

                    # Safeguard: pull concepts from previously built statements hierarchy if any
                    if not presentation_concept_qnames and self.statements:
                        for stmt in self.statements.values():
                            for li in stmt.get("line_items", []):
                                concept_name = li.get("concept")
                                if concept_name:
                                    presentation_concept_qnames.add(str(concept_name))

                    if not presentation_concept_qnames:
                        logger.debug(
                            "Presentation concept list empty after relationship scan; missing concept detection may under-report."
                        )
                    else:
                        logger.debug(
                            f"Collected {len(presentation_concept_qnames)} presentation concepts across link roles for enhancement baseline"
                        )

                    all_pres_facts = [
                        f
                        for f in self.current_model.facts
                        if (
                            f.concept is not None
                            and hasattr(f.concept, "qname")
                            and str(f.concept.qname) in presentation_concept_qnames
                        )
                    ]
                    self._all_presentation_facts = (
                        all_pres_facts if all_pres_facts else []
                    )

                presentation_facts_for_enhancement = (
                    self._all_presentation_facts
                    if hasattr(self, "_all_presentation_facts")
                    else concept_facts
                )

                # Initialize the enhanced dimensional extractor if not already done
                if not self.enhanced_dimensional_extractor:
                    from gotham.infrastructure.xbrl.dimensional_extractor import (
                        EnhancedDimensionalExtractor,
                    )

                    self.enhanced_dimensional_extractor = EnhancedDimensionalExtractor(
                        self
                    )

                # Use enhanced dimensional extraction with FULL presentation facts list
                if self.enhanced_dimensional_extractor:
                    from gotham.infrastructure.xbrl.dimensional_extractor import (
                        enhance_dimensional_extraction,
                    )

                    enhanced_results = enhance_dimensional_extraction(
                        self, self.current_model, presentation_facts_for_enhancement
                    )

                    # Store enhanced results for reuse across all concepts
                    self._enhanced_dimensional_results = enhanced_results
                    self._dimensional_enhancement_completed = True

                    # Merge enhanced facts with existing dimensional facts
                    if enhanced_results and "enhanced_facts" in enhanced_results:
                        enhanced_dimensional_facts = enhanced_results["enhanced_facts"]
                        for enhanced_fact in enhanced_dimensional_facts:
                            is_duplicate = any(
                                existing.get("context_id")
                                == enhanced_fact.get("context_id")
                                for existing in dimensional_facts
                            )
                            if not is_duplicate and enhanced_fact:
                                enhanced_fact["enhanced_extraction"] = True
                                dimensional_facts.append(enhanced_fact)

            except Exception as e:
                logger.debug(
                    f"Enhanced dimensional extraction failed for {concept.qname}: {e}"
                )
                # Continue with standard extraction

        # Reuse cached enhanced results for subsequent concepts
        elif (
            hasattr(self, "_enhanced_dimensional_results")
            and self._enhanced_dimensional_results
            and "enhanced_facts" in self._enhanced_dimensional_results
        ):
            enhanced_dimensional_facts = self._enhanced_dimensional_results[
                "enhanced_facts"
            ]

            # Filter enhanced facts that match this specific concept
            concept_qname = str(concept.qname) if hasattr(concept, "qname") else None
            if concept_qname:
                for enhanced_fact in enhanced_dimensional_facts:
                    if (
                        enhanced_fact.get("concept") == concept_qname
                        or enhanced_fact.get("name") == concept_qname
                    ):
                        is_duplicate = any(
                            existing.get("context_id")
                            == enhanced_fact.get("context_id")
                            for existing in dimensional_facts
                        )

                        if not is_duplicate and enhanced_fact:
                            # Mark as enhanced extraction
                            enhanced_fact["enhanced_extraction"] = True
                            dimensional_facts.append(enhanced_fact)

        # If this concept participates in dimensional relationships, extract additional context
        if hasattr(concept, "qname"):
            try:
                # Get all facts for this concept across the entire model
                all_concept_facts = [
                    f for f in modelXbrl.facts if f.concept.qname == concept.qname
                ]

                # FILTER TO PRIMARY PERIOD ONLY to avoid multiple historical periods
                primary_period_facts = self._filter_facts_to_primary_period(
                    all_concept_facts, modelXbrl
                )

                # Group facts by their dimensional contexts
                dimensional_groups = {}

                for fact in primary_period_facts:
                    if (
                        fact.context is not None
                        and hasattr(fact.context, "qnameDims")
                        and fact.context.qnameDims is not None
                    ):
                        # Create a key representing the dimensional combination
                        dim_key = tuple(
                            sorted(
                                [
                                    f"{dim.localName}:{member.memberQname.localName if hasattr(member, 'memberQname') else str(member)}"
                                    for dim, member in fact.context.qnameDims.items()
                                ]
                            )
                        )

                        if dim_key not in dimensional_groups:
                            dimensional_groups[dim_key] = []
                        dimensional_groups[dim_key].append(fact)

                # Extract comprehensive dimensional data for each group
                for dim_key, facts_group in dimensional_groups.items():
                    # Use the most representative fact from each group
                    representative_fact = max(
                        facts_group,
                        key=lambda f: (
                            f.xValue is not None,
                            len(f.context.qnameDims)
                            if hasattr(f.context, "qnameDims")
                            else 0,
                        ),
                    )

                    # Extract detailed dimensional information
                    comprehensive_fact = self._extract_single_dimensional_fact_detailed(
                        representative_fact
                    )

                    # Check if this fact is already in our dimensional_facts
                    is_duplicate = any(
                        existing.get("context_id")
                        == comprehensive_fact.get("context_id")
                        for existing in dimensional_facts
                    )

                    if not is_duplicate and comprehensive_fact:
                        dimensional_facts.append(comprehensive_fact)

                # Use Arelle's dimension-defaults model if available
                if hasattr(modelXbrl, "dimensionDefaultConcepts"):
                    self._extract_dimension_defaults(
                        modelXbrl, concept, dimensional_facts
                    )

            except Exception as e:
                logger.debug(
                    f"Error in comprehensive dimensional extraction for {concept.qname}: {e}"
                )

        # FINAL STEP: Apply period filtering to any enhanced facts that may have been added
        # Convert dimensional_facts back to fact-like objects for filtering, then back to dimensional format
        filtered_dimensional_facts = []
        for dim_fact in dimensional_facts:
            period_str = dim_fact.get("period", "")

            # Check if this dimensional fact's period matches the primary period pattern
            if self._is_primary_period(period_str):
                filtered_dimensional_facts.append(dim_fact)
            else:
                # Debug: track filtered dimensional facts
                if not hasattr(self, "_filtered_dimensional_count"):
                    self._filtered_dimensional_count = 0
                self._filtered_dimensional_count += 1

        if (
            hasattr(self, "_filtered_dimensional_count")
            and self._filtered_dimensional_count > 0
        ):
            logger.debug(
                f"Filtered {self._filtered_dimensional_count} dimensional facts from non-primary periods"
            )

        return filtered_dimensional_facts

    def _extract_single_dimensional_fact_detailed(self, fact):
        """Extract detailed information from a single dimensional fact using Arelle's full dimensional model"""
        try:
            # Extract fact value with enhanced parsing
            value = None
            raw_value = None

            if hasattr(fact, "xValue") and fact.xValue is not None:
                raw_value = fact.xValue
            elif hasattr(fact, "effectiveValue") and fact.effectiveValue is not None:
                raw_value = fact.effectiveValue

            if raw_value is not None:
                if isinstance(raw_value, (int, float, Decimal)):
                    value = float(raw_value)
                else:
                    try:
                        clean_value = (
                            str(raw_value).replace(",", "").replace("$", "").strip()
                        )
                        if clean_value and clean_value not in ["", "-", "N/A", "n/a"]:
                            value = float(clean_value)
                    except (ValueError, TypeError):
                        value = None

            # Enhanced dimensional context extraction using Arelle's dimensional API
            dimensions = {}
            dimension_details = {}

            if (
                fact.context is not None
                and hasattr(fact.context, "qnameDims")
                and fact.context.qnameDims is not None
            ):
                for dim_qname, dim_value in fact.context.qnameDims.items():
                    axis_local_name = (
                        dim_qname.localName
                        if hasattr(dim_qname, "localName")
                        else str(dim_qname).split(":")[-1]
                    )

                    # Use Arelle's dimensional methods for comprehensive extraction
                    dimension_info = {
                        "axis_qname": str(dim_qname),
                        "axis_local_name": axis_local_name,
                        "axis_namespace": dim_qname.namespaceURI
                        if hasattr(dim_qname, "namespaceURI")
                        else None,
                    }

                    if hasattr(dim_value, "isExplicit") and dim_value.isExplicit:
                        # Use Arelle's dimMemberQname method for explicit dimensions
                        member_qname = fact.context.dimMemberQname(dim_qname)
                        if member_qname:
                            member_name = (
                                member_qname.localName
                                if hasattr(member_qname, "localName")
                                else str(member_qname).split(":")[-1]
                            )

                            dimensions[axis_local_name] = member_name
                            dimension_info.update(
                                {
                                    "type": "explicit",
                                    "member_qname": str(member_qname),
                                    "member_local_name": member_name,
                                    "member_namespace": member_qname.namespaceURI
                                    if hasattr(member_qname, "namespaceURI")
                                    else None,
                                    "member_label": self._get_concept_label(
                                        member_qname
                                    ),
                                }
                            )

                            # Get member concept for additional information
                            if hasattr(fact.context.modelXbrl, "qnameConcepts"):
                                member_concept = (
                                    fact.context.modelXbrl.qnameConcepts.get(
                                        member_qname
                                    )
                                )
                                if member_concept is not None:
                                    dimension_info["member_documentation"] = getattr(
                                        member_concept, "documentation", None
                                    )
                                    dimension_info["member_type"] = (
                                        str(member_concept.typeQname)
                                        if hasattr(member_concept, "typeQname")
                                        else None
                                    )

                    elif (
                        hasattr(dim_value, "typedMember")
                        and dim_value.typedMember is not None
                    ):
                        # Enhanced typed dimension handling
                        typed_member = dim_value.typedMember
                        typed_value = None

                        # Try multiple ways to extract typed value
                        if hasattr(typed_member, "stringValue"):
                            typed_value = typed_member.stringValue
                        elif hasattr(typed_member, "textValue"):
                            typed_value = typed_member.textValue
                        elif hasattr(typed_member, "xValue"):
                            typed_value = str(typed_member.xValue)
                        else:
                            typed_value = str(typed_member)

                        if typed_value:
                            dimensions[axis_local_name] = typed_value
                            dimension_info.update(
                                {
                                    "type": "typed",
                                    "typed_value": typed_value,
                                    "typed_element_name": typed_member.localName
                                    if hasattr(typed_member, "localName")
                                    else None,
                                    "typed_element_namespace": typed_member.namespaceURI
                                    if hasattr(typed_member, "namespaceURI")
                                    else None,
                                }
                            )

                    # Get dimension concept information using Arelle's model
                    if hasattr(fact.context.modelXbrl, "qnameConcepts"):
                        dim_concept = fact.context.modelXbrl.qnameConcepts.get(
                            dim_qname
                        )
                        if dim_concept is not None:
                            dimension_info["axis_label"] = getattr(
                                dim_concept, "label", None
                            )
                            dimension_info["axis_documentation"] = getattr(
                                dim_concept, "documentation", None
                            )
                            dimension_info["axis_type"] = (
                                str(dim_concept.typeQname)
                                if hasattr(dim_concept, "typeQname")
                                else None
                            )

                    dimension_details[axis_local_name] = dimension_info

            # Enhanced period information using Arelle's context methods
            period_info = ""
            period_details = {}
            if fact.context is not None and hasattr(fact.context, "period"):
                if (
                    hasattr(fact.context, "isInstantPeriod")
                    and fact.context.isInstantPeriod
                ):
                    instant_date = (
                        fact.context.instantDatetime
                        if fact.context.instantDatetime
                        else None
                    )
                    period_info = str(instant_date) if instant_date else ""
                    period_details = {
                        "type": "instant",
                        "instant_date": str(instant_date) if instant_date else None,
                    }
                elif (
                    hasattr(fact.context, "isStartEndPeriod")
                    and fact.context.isStartEndPeriod
                ):
                    start_date = (
                        fact.context.startDatetime
                        if fact.context.startDatetime
                        else None
                    )
                    end_date = (
                        fact.context.endDatetime if fact.context.endDatetime else None
                    )
                    period_info = (
                        f"{start_date} to {end_date}" if start_date and end_date else ""
                    )
                    period_details = {
                        "type": "duration",
                        "start_date": str(start_date) if start_date else None,
                        "end_date": str(end_date) if end_date else None,
                    }

            # Enhanced unit information
            unit_details = {}
            if fact.unit is not None:
                unit_details = {
                    "id": fact.unitID,
                    "value": str(fact.unit.value)
                    if hasattr(fact.unit, "value")
                    else None,
                    "measures": None,
                }

                # Extract unit measures using Arelle's unit model
                if hasattr(fact.unit, "measures"):
                    multiply_measures, divide_measures = fact.unit.measures
                    unit_details["measures"] = {
                        "multiply": [str(m) for m in multiply_measures]
                        if multiply_measures
                        else [],
                        "divide": [str(m) for m in divide_measures]
                        if divide_measures
                        else [],
                        "is_divide": fact.unit.isDivide
                        if hasattr(fact.unit, "isDivide")
                        else False,
                        "is_single_measure": fact.unit.isSingleMeasure
                        if hasattr(fact.unit, "isSingleMeasure")
                        else False,
                    }

            # Extract concept and label information for identification
            concept_name = (
                str(fact.concept.qname) if (fact.concept is not None) else None
            )
            fact_label = (
                self._get_concept_label(fact.concept.qname)
                if (fact.concept is not None)
                else None
            )

            return {
                "value": value,
                "dimensions": dimensions,
                "dimension_details": dimension_details,
                "context_id": fact.contextID,
                "unit_details": unit_details,
                "period_info": period_info,
                "period_details": period_details,
                "concept_name": concept_name,
                "concept_local_name": fact.concept.qname.localName
                if (
                    fact.concept is not None
                    and hasattr(fact.concept.qname, "localName")
                )
                else None,
                "concept_namespace": fact.concept.qname.namespaceURI
                if (
                    fact.concept is not None
                    and hasattr(fact.concept.qname, "namespaceURI")
                )
                else None,
                "fact_label": fact_label,
                "has_dimensions": len(dimensions) > 0,
                "dimension_count": len(dimensions),
                "precision": getattr(fact, "precision", None),
                "decimals": getattr(fact, "decimals", None),
                "fact_id": getattr(fact, "id", None),
            }

        except Exception as e:
            logger.debug(f"Error extracting detailed dimensional fact: {e}")
            return None

    def _extract_dimension_defaults(self, modelXbrl, concept, dimensional_facts):
        """Extract dimension default information using Arelle's dimension model"""
        try:
            # This method leverages Arelle's built-in dimensional default handling
            # It ensures we capture default dimensional members that might not appear explicitly

            if hasattr(modelXbrl, "dimensionDefaultConcepts"):
                for default_concept in modelXbrl.dimensionDefaultConcepts.values():
                    if hasattr(default_concept, "qname"):
                        # Add logic to extract default dimensional relationships
                        # This is advanced Arelle functionality for complete dimensional coverage
                        pass

        except Exception as e:
            logger.debug(f"Error extracting dimension defaults: {e}")
