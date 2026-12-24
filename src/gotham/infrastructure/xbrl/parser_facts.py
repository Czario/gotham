"""``FlexibleXBRLExtractor`` primary fact selection, concept labels and fact values (F10, D-139).

Methods moved verbatim from ``parser.py``; the extractor class there
combines this mixin with the others.
"""

from gotham.domain.forms import is_quarterly_form
import logging
from decimal import Decimal
from gotham.domain.periods.fiscal import is_annual_form


# The Arelle log filter is shared (C11f, D-66).


from gotham.infrastructure.xbrl.parser_models import ExtractorMixinBase

logger = logging.getLogger(__name__)

# The arelle-release package is the canonical Arelle installation; no manual path needed.


# Import SEC URL Detector for intelligent XBRL file discovery


class FactMixin(ExtractorMixinBase):
    """Mixin of ``FlexibleXBRLExtractor``: primary fact selection, concept labels and fact values."""

    def _select_best_primary_fact(self, facts):
        """Select the best primary fact with improved scoring and period duration filtering"""

        if not facts:
            return None

        if len(facts) == 1:
            return facts[0]

        # Import period utilities for strict filtering
        from gotham.domain.periods.fiscal import (
            PeriodParser,
            PeriodMatcher,
        )

        scored_facts = []
        target_form_type = (
            getattr(self, "target_form_type", None)
            or getattr(self, "filing_form_type", None)
            or (getattr(self, "filing_info", None) or {})
            .get("entity_info", {})
            .get("document_type")
        )

        for fact in facts:
            score = 0

            # Context validation with proper null checking
            if fact.context is None or not hasattr(fact.context, "period"):
                continue

            # Period type and duration filtering
            period_end = None
            period_start = None
            duration_months = None

            if (
                hasattr(fact.context, "isInstantPeriod")
                and fact.context.isInstantPeriod
            ):
                score += 1000
                period_end = fact.context.instantDatetime
                # Instant periods are always fine
            elif (
                hasattr(fact.context, "isStartEndPeriod")
                and fact.context.isStartEndPeriod
            ):
                period_end = fact.context.endDatetime
                period_start = fact.context.startDatetime

                # Calculate duration for filtering
                if period_start and period_end:
                    duration_months = PeriodParser.calculate_duration_months(
                        period_start, period_end
                    )

                    # CRITICAL: FISCAL YEAR VALIDATION
                    # Extract fiscal year and fiscal year end from company_info if available
                    fiscal_year = None
                    fiscal_year_end_code = None
                    if self.company_info:
                        fiscal_year = self.company_info.get("fiscal_year")
                        fiscal_year_end_code = self.company_info.get(
                            "fiscal_year_end_code"
                        )
                        logger.debug(
                            f"Fact selection fiscal info: FY={fiscal_year}, FYE={fiscal_year_end_code}"
                        )

                    # If we have fiscal information, validate the period belongs to the correct fiscal year
                    # This prevents selecting comparative/prior year periods (e.g., 2012 Q2 when we want 2013 Q2)
                    if (
                        fiscal_year
                        and fiscal_year_end_code
                        and is_quarterly_form(target_form_type)
                    ):
                        from gotham.domain.periods.fiscal import FiscalYearCalculator

                        fy_conv = (self.company_info or {}).get(
                            "fiscal_year_convention", "end"
                        )
                        period_fiscal_year = (
                            FiscalYearCalculator.determine_fiscal_year_from_date(
                                period_end,
                                fiscal_year_end_code,
                                fiscal_year_convention=fy_conv,
                            )
                        )

                        logger.debug(
                            f"Fiscal year validation for {fact.qname}: period_end={period_end}, period_fiscal_year={period_fiscal_year}, target_fiscal_year={fiscal_year}"
                        )

                        if period_fiscal_year != fiscal_year:
                            # Wrong fiscal year - skip this fact completely
                            # This is comparative/prior year data, not current period data
                            logger.debug(
                                f"SKIPPING fact {fact.qname} - wrong fiscal year: {period_fiscal_year} != {fiscal_year}"
                            )
                            continue

                    # STRICT PERIOD FILTERING with statement-type awareness
                    # Cash flow statements use YTD (cumulative) periods even in quarterly filings
                    statement_type = getattr(self, "current_statement_type", None)
                    is_cash_flow = statement_type in (
                        "cash_flow_statement",
                        "cash_flow",
                        "cash_flows",
                    )

                    logger.debug(
                        f"Period filtering for {fact.qname}: statement_type={statement_type}, is_cash_flow={is_cash_flow}, duration={duration_months:.2f} months"
                    )

                    if target_form_type and "10-Q" in target_form_type:
                        # For quarterly filings, handle based on statement type
                        if is_cash_flow:
                            # Cash flow: strictly use YTD cumulative periods for the target quarter
                            # Q1: ~3 months, Q2: ~6 months, Q3: ~9 months, Q4: ~12 months
                            target_quarter = self._get_target_quarter()
                            if target_quarter == 1:
                                expected_duration = 3.0
                            elif target_quarter == 2:
                                expected_duration = 6.0
                            elif target_quarter == 3:
                                expected_duration = 9.0
                            elif target_quarter == 4:
                                expected_duration = 12.0
                            else:
                                expected_duration = None

                            if expected_duration is not None:
                                if abs(duration_months - expected_duration) <= 1.0:
                                    score += 2000
                                    logger.debug(
                                        f"✅ Accepted target Q{target_quarter} cash flow period: {duration_months:.2f} months"
                                    )
                                else:
                                    # Reject non-matching periods (e.g. 3-month income statement facts in Q2/Q3 cash flow)
                                    logger.debug(
                                        f"❌ Rejected non-matching cash flow period for Q{target_quarter}: {duration_months:.2f} months (expected ~{expected_duration:.0f}m)"
                                    )
                                    continue
                            else:
                                # Fallback when quarter is unknown: prefer longer YTD cumulative periods
                                if duration_months >= 2.9:
                                    score += int(duration_months * 200)
                                    logger.debug(
                                        f"✅ Accepted cash flow period: {duration_months:.2f} months"
                                    )
                                else:
                                    logger.debug(
                                        f"❌ Rejected too-short cash flow period: {duration_months:.2f} months"
                                    )
                                    continue
                        else:
                            # Income/balance sheet: Strictly quarterly only
                            if PeriodMatcher.reject_non_quarterly_period(
                                duration_months, target_form_type
                            ):
                                # Skip this fact - it's a cumulative period (6, 9, 12 months)
                                logger.debug(
                                    f"❌ Rejected non-quarterly period for income/balance sheet: {duration_months:.2f} months"
                                )
                                continue

                            # Bonus for being exactly quarterly
                            if PeriodMatcher.is_strictly_quarterly_period(
                                duration_months
                            ):
                                score += 1200  # Higher than instant periods
                            else:
                                score += 800
                    elif is_annual_form(target_form_type):
                        # For annual filings, prefer annual periods
                        if abs(duration_months - 12.0) <= 1.0:
                            score += 1200  # Annual period
                        else:
                            score += 400  # Non-annual period (lower priority)
                    else:
                        # Unknown filing type - be conservative
                        score += 800
                else:
                    continue
            else:
                continue

            # Recency bonus
            if period_end and hasattr(period_end, "toordinal"):
                score += period_end.toordinal()

            # Dimensional context scoring with unwanted context filtering
            context = fact.context
            if (
                hasattr(context, "qnameDims")
                and context.qnameDims is not None
                and len(context.qnameDims) > 0
            ):
                # Check if this fact has unwanted dimensional contexts (forecast, scenario, estimates)
                has_unwanted_context = False
                for dim_qname, dim_value in context.qnameDims.items():
                    dim_axis = str(dim_qname)

                    # Check for excluded axes
                    excluded_axes = {
                        "srt:StatementScenarioAxis",
                        "us-gaap:ChangeInAccountingEstimateByTypeAxis",
                        "us-gaap:ChangeInAccountingPrincipleAxis",
                        "us-gaap:ErrorCorrectionAxis",
                        "us-gaap:RestatementAxis",
                    }
                    if dim_axis in excluded_axes:
                        has_unwanted_context = True
                        break

                    # Check for excluded members
                    if hasattr(dim_value, "memberQname") and dim_value.memberQname:
                        member_qname = str(dim_value.memberQname)
                        excluded_members = {
                            "srt:ScenarioForecastMember",
                            "us-gaap:ScenarioForecastMember",
                            "srt:ScenarioUnspecifiedMember",
                            "us-gaap:ScenarioUnspecifiedMember",
                        }
                        if member_qname in excluded_members:
                            has_unwanted_context = True
                            break

                if has_unwanted_context:
                    # Heavily penalize facts with forecast/scenario/estimate contexts
                    score -= 10000  # This should exclude them from selection
                else:
                    score += 200  # Has dimensions but they're acceptable
            else:
                score += 500  # No dimensions - consolidated total

            # Value presence
            if fact.xValue is not None:
                score += 100

            scored_facts.append((score, fact, duration_months))

        if not scored_facts:
            logger.debug(
                f"No facts passed validation for {facts[0].qname if facts else 'unknown'} - falling back to best undimensioned/latest fact"
            )
            if facts and "DepreciationDepletionAndAmortization" in str(facts[0].qname):
                logger.warning(
                    f"FALLBACK for Depreciation: using fallback fact with context {facts[0].contextID}"
                )

            # Never fall back to an arbitrary fact: prefer the consolidated
            # (undimensioned) fact, then the most recent period.  Picking
            # ``facts[0]`` previously returned a dimensional member value
            # (e.g. "Products" revenue) as the line item's total.
            def _fallback_rank(f):
                ctx = f.context
                dims = getattr(ctx, "qnameDims", None)
                has_dims = 1 if (dims is not None and len(dims) > 0) else 0
                end = getattr(ctx, "endDatetime", None) or getattr(
                    ctx, "instantDatetime", None
                )
                try:
                    ordinal = end.toordinal()
                except Exception:
                    ordinal = 0
                # Prefer undimensioned (consolidated) facts, then the latest period.
                return (0 if has_dims else 1, ordinal, str(getattr(f, "contextID", "")))

            return max(facts, key=_fallback_rank) if facts else None

        # A slice (one segment, one kind of asset) is not the line's total, however
        # recent it is: it only stands in when the filing has no total at all (D-276)
        totals = [
            s for s in scored_facts if not getattr(s[1].context, "qnameDims", None)
        ]
        scored_facts = totals or scored_facts

        # Log period filtering results for debugging
        best_fact_info = max(scored_facts, key=lambda x: x[0])
        best_fact, best_score, best_duration = (
            best_fact_info[1],
            best_fact_info[0],
            best_fact_info[2],
        )

        if best_duration and target_form_type:
            logger.debug(
                f"Selected primary fact with {best_duration:.1f} months duration for {target_form_type} filing"
            )

        # Log the selected fact details for depreciation
        if "DepreciationDepletionAndAmortization" in str(best_fact.qname):
            logger.debug(f"SELECTED BEST FACT for {best_fact.qname}:")
            logger.debug(f"  Context: {best_fact.contextID}")
            logger.debug(f"  Value: {best_fact.effectiveValue}")
            if (
                hasattr(best_fact.context, "isStartEndPeriod")
                and best_fact.context.isStartEndPeriod
            ):
                logger.debug(
                    f"  Period: {best_fact.context.startDatetime} to {best_fact.context.endDatetime}"
                )

        return best_fact

    def _get_concept_label(self, concept_qname):
        """Get human-readable label for a concept using Arelle's label functionality"""
        try:
            if hasattr(concept_qname, "localName"):
                # Try to find the concept in the model
                for concept in (
                    self.model_manager.modelXbrl.qnameConcepts.values()
                    if self.model_manager.modelXbrl
                    else []
                ):
                    if hasattr(concept, "qname") and concept.qname == concept_qname:
                        if hasattr(concept, "label") and concept.label():
                            return concept.label()
                        else:
                            return concept_qname.localName
                return concept_qname.localName
            else:
                return str(concept_qname).split(":")[-1]
        except Exception:
            return str(concept_qname).split(":")[-1] if concept_qname else "Unknown"

    def _extract_fact_value(self, fact):
        """Extract comprehensive fact value using Arelle's fact model"""
        if not fact:
            return None

        try:
            # Try multiple value extraction methods in order of preference
            value = None
            raw_value = None
            value_type = None

            # 1. Try xValue (Arelle's processed value)
            if hasattr(fact, "xValue") and fact.xValue is not None:
                raw_value = fact.xValue
                value_type = "xValue"

            # 2. Try effectiveValue (Arelle's effective value after transformations)
            elif hasattr(fact, "effectiveValue") and fact.effectiveValue is not None:
                raw_value = fact.effectiveValue
                value_type = "effectiveValue"

            # 3. Try value property (basic value)
            elif hasattr(fact, "value") and fact.value is not None:
                raw_value = fact.value
                value_type = "value"

            # 4. Try textValue (string representation)
            elif hasattr(fact, "textValue") and fact.textValue is not None:
                raw_value = fact.textValue
                value_type = "textValue"

            # 5. Try stringValue (another string representation)
            elif hasattr(fact, "stringValue") and fact.stringValue is not None:
                raw_value = fact.stringValue
                value_type = "stringValue"

            if raw_value is not None:
                # Handle different value types
                if isinstance(raw_value, (int, float, Decimal)):
                    value = float(raw_value)
                elif isinstance(raw_value, bool):
                    value = raw_value
                elif isinstance(raw_value, str):
                    # Try to parse numeric values from strings
                    try:
                        # Remove common formatting characters
                        clean_value = (
                            str(raw_value)
                            .replace(",", "")
                            .replace("$", "")
                            .replace("(", "-")
                            .replace(")", "")
                            .strip()
                        )

                        # Skip empty or placeholder values
                        if clean_value and clean_value not in [
                            "",
                            "-",
                            "N/A",
                            "n/a",
                            "nil",
                            "NULL",
                        ]:
                            # Try to convert to float
                            if "." in clean_value or "e" in clean_value.lower():
                                value = float(clean_value)
                            else:
                                # Try integer first, then float
                                try:
                                    value = int(clean_value)
                                except ValueError:
                                    value = float(clean_value)
                        else:
                            # Keep string values that couldn't be converted
                            value = str(raw_value) if raw_value != "" else None
                    except (ValueError, TypeError):
                        # Keep as string if numeric conversion fails
                        value = str(raw_value) if raw_value != "" else None
                else:
                    # For other types, convert to string
                    value = str(raw_value) if raw_value != "" else None

            # Additional value metadata
            value_info = {
                "value": value,
                "raw_value": str(raw_value) if raw_value is not None else None,
                "value_type": value_type,
                "is_numeric": isinstance(value, (int, float)),
                "is_nil": getattr(fact, "isNil", False)
                if hasattr(fact, "isNil")
                else False,
                "precision": getattr(fact, "precision", None),
                "decimals": getattr(fact, "decimals", None),
            }

            # Check for nil or empty values using Arelle's methods
            if hasattr(fact, "isNil") and fact.isNil:
                value_info["value"] = None
                value_info["is_nil"] = True

            # Return just the value for backwards compatibility, but info is available
            return value

        except Exception as e:
            logger.debug(f"Error extracting fact value: {e}")
            return None
