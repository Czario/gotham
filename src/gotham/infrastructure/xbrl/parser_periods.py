"""``FlexibleXBRLExtractor`` reporting-period selection: which contexts and facts belong to the filing's primary period (F10, D-139).

Methods moved verbatim from ``parser.py``; the extractor class there
combines this mixin with the others.
"""

from gotham.domain.forms import is_quarterly_form
import logging
from typing import Dict, Optional, Any
import re
from gotham.domain.periods.fiscal import is_annual_form


# The Arelle log filter is shared (C11f, D-66).


from gotham.infrastructure.xbrl.parser_models import ExtractorMixinBase

logger = logging.getLogger(__name__)

# The arelle-release package is the canonical Arelle installation; no manual path needed.


# Import SEC URL Detector for intelligent XBRL file discovery


class PeriodMixin(ExtractorMixinBase):
    """Mixin of ``FlexibleXBRLExtractor``: reporting-period selection: which contexts and facts belong to the filing's primary period."""

    def _extract_primary_period_from_contexts(
        self, modelXbrl, entity_info: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Extract primary period information directly from XBRL contexts"""

        from datetime import datetime

        # Validate document_period_end looks like YYYY-MM-DD before trusting it.
        # Old XBRL filings (pre-2012) may have numeric facts whose qname contains
        # 'PeriodEnd' as a substring (e.g. share counts), causing garbage values.
        _raw_doc_period = entity_info.get("document_period_end")
        if _raw_doc_period and not re.match(
            r"^\d{4}-\d{2}-\d{2}$", str(_raw_doc_period).strip()
        ):
            logger.warning(
                f"Ignoring non-date document_period_end from XBRL entity info: {_raw_doc_period!r}"
            )
            _raw_doc_period = None

        primary_period_info = {
            "instant_period": None,  # For balance sheet (point in time)
            "duration_period": None,  # For income statement, cash flow (period)
            "fiscal_year_end": None,  # Fiscal year end date
            "fiscal_year": None,  # Fiscal year number
            "document_period_end": _raw_doc_period,
            "fiscal_period": entity_info.get("fiscal_period"),
        }

        # PRIORITY 1: Use fiscal year/period directly from XBRL if available
        xbrl_fiscal_year = entity_info.get("fiscal_year")
        xbrl_fiscal_period = entity_info.get("fiscal_period")

        if xbrl_fiscal_year:
            try:
                # Validate and use XBRL fiscal year
                fiscal_year_int = int(xbrl_fiscal_year)
                if 1900 <= fiscal_year_int <= 2100:  # Reasonable range check
                    primary_period_info["fiscal_year"] = fiscal_year_int
                    logger.debug(f"Using XBRL fiscal year: {fiscal_year_int}")
                else:
                    logger.debug(
                        f"Invalid XBRL fiscal year {xbrl_fiscal_year}, will calculate"
                    )
            except (ValueError, TypeError):
                logger.debug(
                    f"Invalid XBRL fiscal year format {xbrl_fiscal_year}, will calculate"
                )

        if xbrl_fiscal_period:
            logger.debug(f"Using XBRL fiscal period: {xbrl_fiscal_period}")
            # fiscal_period is already set above

        # Parse document period end for reference
        doc_period_end = None
        if primary_period_info["document_period_end"]:
            try:
                doc_period_end = datetime.strptime(
                    primary_period_info["document_period_end"], "%Y-%m-%d"
                )
                primary_period_info["fiscal_year_end"] = primary_period_info[
                    "document_period_end"
                ]
            except ValueError:
                pass

        # Analyze all contexts to find the primary periods
        instant_contexts = []
        duration_contexts = []

        for context in modelXbrl.contexts.values():
            if not hasattr(context, "period"):
                continue

            # Skip contexts with dimensions (we want consolidated data)
            if (
                hasattr(context, "qnameDims")
                and context.qnameDims is not None
                and len(context.qnameDims) > 0
            ):
                continue

            try:
                if hasattr(context, "isInstantPeriod") and context.isInstantPeriod:
                    # Instant period (balance sheet date)
                    instant_date = context.instantDatetime
                    if instant_date:
                        instant_contexts.append(
                            (str(instant_date), instant_date, context.id)
                        )

                elif hasattr(context, "isStartEndPeriod") and context.isStartEndPeriod:
                    # Duration period (income statement, cash flow period)
                    start_date = context.startDatetime
                    end_date = context.endDatetime
                    if start_date and end_date:
                        duration_days = (end_date - start_date).days
                        period_str = f"{start_date} to {end_date}"
                        duration_contexts.append(
                            (
                                period_str,
                                start_date,
                                end_date,
                                duration_days,
                                context.id,
                            )
                        )
            except:
                continue

        # Find the primary instant period (most recent, matching fiscal year end)
        if instant_contexts and doc_period_end:
            # Sort by date, most recent first
            instant_contexts.sort(key=lambda x: x[1], reverse=True)

            # Find the instant period that matches or is closest to document period end
            best_instant = None
            min_days_diff = float("inf")

            for period_str, instant_date, context_id in instant_contexts:
                days_diff = abs((instant_date.date() - doc_period_end.date()).days)
                if days_diff <= 2:  # Allow 1-2 days difference
                    best_instant = period_str
                    logger.debug(
                        f"Primary instant period found: {best_instant} (context: {context_id})"
                    )
                    break
                elif days_diff < min_days_diff:
                    min_days_diff = days_diff
                    best_instant = period_str

            primary_period_info["instant_period"] = best_instant

        # Find the primary duration period (fiscal year ending around document period end)
        if duration_contexts and doc_period_end:
            # Determine target duration based on filing form type
            filing_form_type = getattr(self, "filing_form_type", None)
            annual_filing = is_annual_form(filing_form_type)
            target_days_min = 350 if annual_filing else 80  # Annual vs Quarterly
            target_days_max = 370 if annual_filing else 100

            # Look for periods matching the filing type and ending around document period end
            matching_periods = []

            for (
                period_str,
                start_date,
                end_date,
                duration_days,
                context_id,
            ) in duration_contexts:
                # Check if period duration matches filing type expectations
                is_duration_match = target_days_min <= duration_days <= target_days_max

                # Annual reports may cover a 53-week fiscal year (up to 400 days).
                if annual_filing and 350 <= duration_days <= 400:
                    is_duration_match = True

                # For 10-Q, be more strict about quarterly periods (80-100 days)
                elif is_quarterly_form(filing_form_type) and 80 <= duration_days <= 100:
                    is_duration_match = True

                if is_duration_match:
                    days_diff = abs((end_date.date() - doc_period_end.date()).days)
                    # Only consider periods ending within 7 days of document period end
                    if days_diff <= 7:
                        matching_periods.append(
                            (
                                period_str,
                                start_date,
                                end_date,
                                days_diff,
                                context_id,
                                duration_days,
                            )
                        )

            if matching_periods:
                # Sort by how close the end date is to document period end, then by duration appropriateness
                matching_periods.sort(
                    key=lambda x: (x[3], abs(x[5] - (365 if annual_filing else 90)))
                )

                best_duration = matching_periods[0][0]  # period_str
                best_context_id = matching_periods[0][4]
                best_duration_days = matching_periods[0][5]
                logger.debug(
                    f"Primary duration period found: {best_duration} ({best_duration_days} days, context: {best_context_id})"
                )
                primary_period_info["duration_period"] = best_duration
            else:
                # Fallback: Look for annual periods (350-370 days) ending around document period end
                annual_periods = []

                for (
                    period_str,
                    start_date,
                    end_date,
                    duration_days,
                    context_id,
                ) in duration_contexts:
                    # Consider as annual if between 350-370 days
                    if 350 <= duration_days <= 370:
                        days_diff = abs((end_date.date() - doc_period_end.date()).days)
                        if (
                            days_diff <= 30
                        ):  # Allow up to 30 days difference for annual periods
                            annual_periods.append(
                                (
                                    period_str,
                                    start_date,
                                    end_date,
                                    days_diff,
                                    context_id,
                                )
                            )

                if annual_periods:
                    # Sort by how close the end date is to document period end
                    annual_periods.sort(key=lambda x: x[3])  # Sort by days_diff

                    best_duration = annual_periods[0][0]  # period_str
                    best_context_id = annual_periods[0][4]
                    logger.debug(
                        f"Primary duration period found (annual fallback): {best_duration} (context: {best_context_id})"
                    )
                    primary_period_info["duration_period"] = best_duration
                else:
                    # Final fallback: use the period closest to document period end
                    closest_periods = []
                    for (
                        period_str,
                        start_date,
                        end_date,
                        duration_days,
                        context_id,
                    ) in duration_contexts:
                        days_diff = abs((end_date.date() - doc_period_end.date()).days)
                        closest_periods.append(
                            (period_str, start_date, end_date, days_diff, context_id)
                        )

                    if closest_periods:
                        closest_periods.sort(key=lambda x: x[3])  # Sort by days_diff
                        best_duration = closest_periods[0][0]
                        best_context_id = closest_periods[0][4]
                        logger.debug(
                            f"Primary duration period (closest match): {best_duration} (context: {best_context_id})"
                        )
                        primary_period_info["duration_period"] = best_duration

        # PRIORITY 3: Calculate fiscal year using centralized extractor (DRY principle)
        if primary_period_info["fiscal_year"] is None:
            # Use centralized fiscal year extraction with fallback chain
            from gotham.domain.periods.fiscal_year_extractor import FiscalYearExtractor

            # Determine end date for calculation
            end_date_for_calc = None
            if primary_period_info["duration_period"]:
                # Extract from duration period
                try:
                    parts = primary_period_info["duration_period"].split(" to ")
                    if len(parts) == 2:
                        end_date_str = parts[1].split(" ")[0]
                        end_date_for_calc = datetime.strptime(end_date_str, "%Y-%m-%d")
                except:
                    pass

            if not end_date_for_calc and doc_period_end:
                end_date_for_calc = doc_period_end

            # Extract fiscal year with metadata for tracking source
            # Safely extract document URI (modelDocument can be None in some cases)
            document_uri = None
            if (
                hasattr(modelXbrl, "modelDocument")
                and modelXbrl.modelDocument is not None
            ):
                document_uri = modelXbrl.modelDocument.uri

            fiscal_year, source = FiscalYearExtractor.extract_fiscal_year_with_metadata(
                entity_info=entity_info,
                end_date=end_date_for_calc,
                document_uri=document_uri,
                company_info=self.company_info,
                fiscal_year_convention=(self.company_info or {}).get(
                    "fiscal_year_convention", "end"
                ),
            )

            if fiscal_year:
                primary_period_info["fiscal_year"] = fiscal_year
                primary_period_info["fiscal_year_source"] = source
                logger.debug(
                    f"✓ Extracted fiscal year {fiscal_year} (source: {source})"
                )

                # Calculate quarter if we have the necessary data
                fiscal_year_end_code = entity_info.get("fiscal_year_end")
                if end_date_for_calc and fiscal_year_end_code:
                    from gotham.domain.periods.fiscal import FiscalYearCalculator

                    _, quarter = FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                        end_date_for_calc,
                        fiscal_year_end_code,
                        None,
                        (self.company_info or {}).get("fiscal_year_convention", "end"),
                    )
                    if quarter:
                        primary_period_info["quarter"] = quarter
            else:
                logger.warning("⚠ Could not extract fiscal year from any source")

        primary_period_info["fiscal_year_convention"] = (self.company_info or {}).get(
            "fiscal_year_convention", "end"
        )
        return primary_period_info

    def _get_target_quarter(self) -> Optional[int]:
        """Extract the target quarter (1, 2, 3, 4) for the filing."""
        q = (self.company_info or {}).get("fiscal_quarter")
        if q in (1, 2, 3, 4):
            return int(q)

        filing_info = getattr(self, "filing_info", None) or {}
        primary = filing_info.get("primary_period_info", {}) or {}
        q = primary.get("quarter")
        if q in (1, 2, 3, 4):
            return int(q)

        fp = primary.get("fiscal_period") or filing_info.get("entity_info", {}).get(
            "fiscal_period"
        )
        if isinstance(fp, str):
            fp = fp.strip().upper()
            if fp == "Q1":
                return 1
            if fp == "Q2":
                return 2
            if fp == "Q3":
                return 3
            if fp in ("Q4", "FY"):
                return 4

        return None

    def _filter_facts_to_primary_period(self, facts, modelXbrl):
        """
        Filter facts to only include those from the primary/current period
        This prevents inclusion of multiple historical periods in dimensional facts
        """
        if not facts:
            return facts

        from datetime import datetime

        # Get the target form type if available
        target_form_type = getattr(self, "filing_form_type", None)

        # Check if this is an older filing (pre-2015) for relaxed filtering
        is_older_filing = getattr(self, "is_older_filing", False)

        # Reset debug counters
        self._filtered_duration_count = 0

        primary_period_facts = []

        # Group facts by period to find the most current periods
        period_groups = {}

        for fact in facts:
            if fact.context is None or not hasattr(fact.context, "period"):
                continue

            # Get period information
            period_key = None
            period_end = None

            if (
                hasattr(fact.context, "isInstantPeriod")
                and fact.context.isInstantPeriod
            ):
                period_end = fact.context.instantDatetime
                period_key = f"instant_{period_end}"
            elif (
                hasattr(fact.context, "isStartEndPeriod")
                and fact.context.isStartEndPeriod
            ):
                period_end = fact.context.endDatetime
                period_start = fact.context.startDatetime
                if period_start and period_end:
                    # Calculate duration in months
                    from gotham.domain.periods.fiscal import PeriodParser

                    duration_months = PeriodParser.calculate_duration_months(
                        period_start, period_end
                    )

                    # Apply period filtering with relaxed rules for older filings (pre-2015)
                    should_include = True
                    if is_quarterly_form(target_form_type):
                        # Relaxed quarterly range for older filings
                        min_months = 2.3 if is_older_filing else 2.5
                        max_months = 4.2 if is_older_filing else 4.0
                        if not (min_months <= duration_months <= max_months):
                            should_include = False
                    elif is_annual_form(target_form_type):
                        # Relaxed annual range for older filings
                        min_months = 10.5 if is_older_filing else 11.0
                        max_months = 13.5 if is_older_filing else 13.0
                        if not (min_months <= duration_months <= max_months):
                            should_include = False
                    else:
                        # Default: prefer annual periods (11-13 months) or quarterly (2.5-4 months)
                        # More lenient for older filings
                        if is_older_filing:
                            if not (
                                (2.3 <= duration_months <= 4.2)
                                or (10.5 <= duration_months <= 13.5)
                            ):
                                should_include = False
                        else:
                            if not (
                                (2.5 <= duration_months <= 4.0)
                                or (11.0 <= duration_months <= 13.0)
                            ):
                                should_include = False

                    if not should_include:
                        # Debug: track filtered facts
                        if not hasattr(self, "_filtered_duration_count"):
                            self._filtered_duration_count = 0
                        self._filtered_duration_count += 1
                        continue

                    period_key = f"duration_{period_end}_{duration_months:.1f}m"

            if period_key and period_end:
                if period_key not in period_groups:
                    period_groups[period_key] = []
                period_groups[period_key].append((fact, period_end))

        # If we have period groups, select the most recent periods
        if period_groups:
            # Debug: show filtering results
            if (
                hasattr(self, "_filtered_duration_count")
                and self._filtered_duration_count > 0
            ):
                logger.debug(
                    f"Duration filtering: excluded {self._filtered_duration_count} facts with inappropriate durations for {target_form_type or 'unknown'} filing"
                )

            # Sort periods by end date (most recent first)
            all_periods = []
            for period_key, facts_list in period_groups.items():
                # Get the most recent fact from this period group
                most_recent_fact = max(
                    facts_list, key=lambda x: x[1] if x[1] else datetime.min
                )
                all_periods.append((period_key, most_recent_fact[1], facts_list))

            # Sort by period end date descending (most recent first)
            all_periods.sort(key=lambda x: x[1] if x[1] else datetime.min, reverse=True)

            # Take facts from the most recent period(s)
            # For financial statements, we typically want the current period only
            if all_periods:
                most_recent_period = all_periods[0]
                primary_period_facts = [fact for fact, _ in most_recent_period[2]]

                logger.debug(
                    f"Filtered to primary period: {most_recent_period[0]} with {len(primary_period_facts)} facts"
                )
        else:
            # Debug: show why no period groups were found
            if (
                hasattr(self, "_filtered_duration_count")
                and self._filtered_duration_count > 0
            ):
                logger.debug(
                    f"All {self._filtered_duration_count} duration facts were filtered out for {target_form_type or 'unknown'} filing"
                )

            # Fallback: if no clear period structure, try a more lenient filter
            logger.debug(
                "No clear period structure found, applying lenient period filtering"
            )

            # Group all facts by period without strict duration filtering
            lenient_period_groups = {}

            for fact in facts:
                if fact.context is None or not hasattr(fact.context, "period"):
                    continue

                period_key = None
                period_end = None

                if (
                    hasattr(fact.context, "isInstantPeriod")
                    and fact.context.isInstantPeriod
                ):
                    period_end = fact.context.instantDatetime
                    period_key = f"instant_{period_end}"
                elif (
                    hasattr(fact.context, "isStartEndPeriod")
                    and fact.context.isStartEndPeriod
                ):
                    period_end = fact.context.endDatetime
                    period_key = f"duration_{period_end}"

                if period_key and period_end:
                    if period_key not in lenient_period_groups:
                        lenient_period_groups[period_key] = []
                    lenient_period_groups[period_key].append((fact, period_end))

            # Select the most recent period from lenient groups
            if lenient_period_groups:
                all_lenient_periods = []
                for period_key, facts_list in lenient_period_groups.items():
                    most_recent_fact = max(
                        facts_list, key=lambda x: x[1] if x[1] else datetime.min
                    )
                    all_lenient_periods.append(
                        (period_key, most_recent_fact[1], facts_list)
                    )

                all_lenient_periods.sort(
                    key=lambda x: x[1] if x[1] else datetime.min, reverse=True
                )

                if all_lenient_periods:
                    most_recent_period = all_lenient_periods[0]
                    primary_period_facts = [fact for fact, _ in most_recent_period[2]]
                    logger.debug(
                        f"Lenient filter applied: {most_recent_period[0]} with {len(primary_period_facts)} facts"
                    )
                else:
                    logger.debug("Still no period structure, using all facts")
                    primary_period_facts = facts
            else:
                logger.debug("No period information available, using all facts")
                primary_period_facts = facts

        return primary_period_facts

    def _is_primary_period(self, period_str):
        """
        Check if a period string represents a primary/current period
        Used for filtering dimensional facts to avoid historical periods
        """
        if not period_str:
            return False

        try:
            from datetime import datetime, timedelta

            # Get the target form type if available
            target_form_type = getattr(self, "filing_form_type", None)

            # Extract dates from period string
            if " to " in period_str:
                # Duration period: "2024-07-01 00:00:00 to 2025-07-01 00:00:00"
                parts = period_str.split(" to ")
                if len(parts) == 2:
                    try:
                        start_str = parts[0].strip()
                        end_str = parts[1].strip()

                        # Parse dates (handle both with and without time)
                        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d"]:
                            try:
                                start_date = datetime.strptime(start_str, fmt)
                                end_date = datetime.strptime(end_str, fmt)
                                break
                            except ValueError:
                                continue
                        else:
                            return False  # Could not parse dates

                        # Calculate duration in months
                        duration_months = (end_date.year - start_date.year) * 12 + (
                            end_date.month - start_date.month
                        )

                        # Apply form-type specific duration filters
                        if is_quarterly_form(target_form_type):
                            # Quarterly: 2.5-4 months
                            return 2.5 <= duration_months <= 4.0
                        elif is_annual_form(target_form_type):
                            # Annual: 11-13 months
                            return 11.0 <= duration_months <= 13.0
                        else:
                            # Default: accept common periods (quarterly or annual)
                            return (2.5 <= duration_months <= 4.0) or (
                                11.0 <= duration_months <= 13.0
                            )
                    except Exception:
                        return False
            else:
                # Instant period: assume it's current if it looks like a recent date
                try:
                    for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d"]:
                        try:
                            period_date = datetime.strptime(period_str.strip(), fmt)
                            # Accept instant periods from the last 3 years (should cover current reporting)
                            cutoff_date = datetime.now() - timedelta(days=3 * 365)
                            return period_date >= cutoff_date
                        except ValueError:
                            continue
                    return False
                except Exception:
                    return False

        except Exception:
            # If anything fails, default to including the fact
            return True

    def _extract_period_info(self, context):
        """Extract comprehensive period information using Arelle's context model"""
        if not context:
            return None

        try:
            period_info = {
                "type": None,
                "period_string": None,
                "start_date": None,
                "end_date": None,
                "instant_date": None,
                "is_forever": False,
            }

            if hasattr(context, "period"):
                # Check for instant period using Arelle's methods
                if hasattr(context, "isInstantPeriod") and context.isInstantPeriod:
                    period_info["type"] = "instant"
                    if context.instantDatetime:
                        instant_date = context.instantDatetime
                        period_info["instant_date"] = str(instant_date)
                        period_info["period_string"] = str(instant_date)

                # Check for duration period using Arelle's methods
                elif hasattr(context, "isStartEndPeriod") and context.isStartEndPeriod:
                    period_info["type"] = "duration"
                    start_date = (
                        context.startDatetime if context.startDatetime else None
                    )
                    end_date = context.endDatetime if context.endDatetime else None

                    if start_date:
                        period_info["start_date"] = str(start_date)
                    if end_date:
                        period_info["end_date"] = str(end_date)

                    if start_date and end_date:
                        period_info["period_string"] = f"{start_date} to {end_date}"
                    elif end_date:
                        period_info["period_string"] = f"ending {end_date}"
                    elif start_date:
                        period_info["period_string"] = f"starting {start_date}"

                # Check for forever period using Arelle's methods
                elif hasattr(context, "isForeverPeriod") and context.isForeverPeriod:
                    period_info["type"] = "forever"
                    period_info["is_forever"] = True
                    period_info["period_string"] = "forever"

                # Add additional period metadata if available
                if hasattr(context.period, "localName"):
                    period_info["period_element"] = context.period.localName

                # Calculate period duration if it's a duration period
                if (
                    period_info["type"] == "duration"
                    and period_info["start_date"]
                    and period_info["end_date"]
                ):
                    try:
                        from datetime import datetime

                        start = datetime.fromisoformat(
                            period_info["start_date"].replace("Z", "+00:00")
                        )
                        end = datetime.fromisoformat(
                            period_info["end_date"].replace("Z", "+00:00")
                        )
                        duration = end - start
                        period_info["duration_days"] = duration.days
                    except Exception:
                        pass

            return period_info

        except Exception as e:
            logger.debug(f"Error extracting period info: {e}")
            return None
