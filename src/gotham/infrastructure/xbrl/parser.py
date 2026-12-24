import logging
from pathlib import Path
import re
import ssl
import time
from typing import Any, Dict, List, Optional
from urllib import request as urllib_request


# The Arelle log filter is shared (C11f, D-66).
from gotham.infrastructure.xbrl.arelle_logging import (  # noqa: E402
    silence_arelle_loggers,
)


logger = logging.getLogger(__name__)

# The arelle-release package is the canonical Arelle installation; no manual path needed.

from arelle import Cntlr, ModelManager

# Import SEC URL Detector for intelligent XBRL file discovery
from gotham.infrastructure.config.settings import sec_user_agent_or
from gotham.infrastructure.sec.url_detector import SECURLDetector

from arelle import XbrlConst


from gotham.infrastructure.xbrl.parser_models import (  # noqa: F401
    DimensionalContext,
    FinancialLineItem,
    _filing_date_from_accession,
)
from gotham.infrastructure.xbrl.parser_periods import PeriodMixin
from gotham.infrastructure.xbrl.parser_statements import StatementMixin
from gotham.infrastructure.xbrl.parser_facts import FactMixin
from gotham.infrastructure.xbrl.parser_dimensions import DimensionMixin


def _concept_names(items: List[Any]) -> set:
    """Concept names of a line item tree, children included."""
    names: set = set()
    for item in items:
        names.add(item.concept_name)
        names |= _concept_names(item.children)
    return names


def _merge_companion_root(main: List[Any], root: Any, present: set) -> None:
    """Add a parenthetical role's lines to the statement.

    The parenthetical usually starts from the same root as the statement itself
    (``StatementOfFinancialPositionAbstract``): its lines then go under that root,
    otherwise the whole tree is added. Concepts already in the statement stay as they are.
    """
    target = next((m for m in main if m.concept_name == root.concept_name), None)
    if target is None:
        main.append(root)
        return
    for child in root.children:
        if child.concept_name not in present:
            target.children.append(child)


def _build_verified_tls_context() -> ssl.SSLContext:
    """Build a verified TLS client context combining system/OpenSSL CAs and certifi.

    Arelle's default ``WebCache.opener`` uses ``truststore.SSLContext`` on macOS,
    which consults Keychain only and ignores OpenSSL's ``DefaultVerifyPaths``
    (such as a configured corporate/sandbox CA file), causing uncached SEC XBRL
    downloads to fail while ``requests`` succeeds. Certificate and hostname
    verification remain strictly enabled (``CERT_REQUIRED``).
    """
    context = ssl.create_default_context()
    try:
        import certifi

        cafile = certifi.where()
        if cafile and Path(cafile).is_file():
            context.load_verify_locations(cafile=cafile)
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "Could not load certifi CA bundle into Arelle TLS context: %s", exc
        )
    verify_paths = ssl.get_default_verify_paths()
    if verify_paths.cafile and Path(verify_paths.cafile).is_file():
        context.load_verify_locations(cafile=verify_paths.cafile)
    return context


def _configure_arelle_web_cache_tls(web_cache: Any) -> None:
    """Install a verified OpenSSL+certifi HTTPS handler on Arelle's ``WebCache``."""
    if getattr(web_cache, "noCertificateCheck", False):
        return
    base_handlers = list(getattr(web_cache, "_baseProxyHandlers", None) or [])
    context = _build_verified_tls_context()
    opener = urllib_request.build_opener(
        *base_handlers,
        urllib_request.HTTPSHandler(context=context),
    )
    opener.addheaders = [
        ("User-Agent", getattr(web_cache, "httpUserAgent", "") or sec_user_agent_or()),
        ("Accept-Encoding", "gzip, deflate"),
    ]
    web_cache._opener = opener


class FlexibleXBRLExtractor(PeriodMixin, StatementMixin, FactMixin, DimensionMixin):
    """Enhanced XBRL extractor supporting multiple taxonomies and international standards"""

    def __init__(
        self,
        taxonomy_preference: Optional[List[str]] = None,
        enable_enhanced_dimensions: bool = True,
        company_info: Optional[Dict] = None,
        filing_form_type: Optional[str] = None,
        filing_date: Optional[str] = None,
    ):
        """Initialize with taxonomy preference order and enhanced dimensional support"""

        # Initialize Arelle controller normally
        self.ctrl = Cntlr.Cntlr()
        # SEC refuses Arelle's default User-Agent (403), which left a cold
        # schema cache with 0 facts; fetch with ours (D-159, KB-23).
        self.ctrl.webCache.httpUserAgent = sec_user_agent_or()
        _configure_arelle_web_cache_tls(self.ctrl.webCache)
        self.model_manager = ModelManager.ModelManager(self.ctrl)

        # Suppress noisy Arelle warnings - apply comprehensive filtering
        silence_arelle_loggers()

        # Initialize SEC URL Detector for intelligent XBRL file discovery
        self.url_detector = SECURLDetector()

        # Default taxonomy preference: US-GAAP, IFRS, then any others
        if taxonomy_preference is None:
            self.taxonomy_preference = [
                "us-gaap",
                "ifrs-full",
                "dei",
                "country",
                "srt",
                "invest",
            ]
        else:
            self.taxonomy_preference = taxonomy_preference

        # Enhanced dimensional extraction support
        self.enable_enhanced_dimensions = enable_enhanced_dimensions
        self.enhanced_dimensional_extractor = None

        # Company information for fiscal year calculations
        self.company_info = company_info or {}

        # Filing form type for period filtering (10-Q, 10-K, etc.)
        self.target_form_type = filing_form_type
        # Older selection helpers read this attribute; keep it aligned with the
        # canonical target_form_type until those call sites are consolidated.
        self.filing_form_type = filing_form_type

        # Authoritative filing date (YYYY-MM-DD) from the SEC submissions API.
        # When absent the date is approximated from the accession number.
        self.filing_date = filing_date

        # Cache for discovered taxonomies and concepts
        self.discovered_taxonomies = set()
        self.statement_concepts_cache = {}
        # Ensure statements container always exists (used later for fallback presentation concept collection)
        self.statements = {}

        # Flag for older filings (pre-2015) to enable relaxed extraction rules
        self.is_older_filing = False

        if self.enable_enhanced_dimensions:
            logger.debug("Enhanced dimensional extraction enabled")
        else:
            logger.debug("Standard dimensional extraction enabled")

        if self.target_form_type:
            logger.debug(
                f"Filing form type: {self.target_form_type} - applying strict period filtering"
            )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        # Cleanup if needed
        pass

    def _resolve_optimal_xbrl_url(self, filing_url: str) -> str:
        """
        Intelligently resolve the optimal XBRL URL using SECURLDetector.
        Extracts CIK, accession number, and filing date from the URL, then uses
        the enhanced URL detector to find the best XBRL instance file.
        """
        import re

        logger.debug(f"Resolving optimal XBRL URL for: {filing_url}")

        # Reset the "no XBRL anywhere" signal for this filing. It is set to True only
        # when the filing has no real XBRL instance and no companion amendment supplies
        # one (i.e. a genuine pre-XBRL-era filing), so the caller can skip it cleanly.
        self._no_xbrl_available = False
        self._xbrl_unreachable = False

        try:
            # Extract CIK and accession number from URL
            url_parts = filing_url.split("/")
            cik = None
            accession_number = None

            # Find CIK and accession number from URL path
            # Pattern: .../edgar/data/{CIK}/{accession_no_dashes}/...
            for i, part in enumerate(url_parts):
                if "data" in part and i + 1 < len(url_parts):
                    cik = url_parts[i + 1]
                    # The next part after CIK should be the accession number (18 digits without dashes)
                    if i + 2 < len(url_parts):
                        accession_part = url_parts[i + 2]
                        if re.match(
                            r"^\d{18}$", accession_part
                        ):  # Exactly 18 digits, no extension
                            accession_number = f"{accession_part[:10]}-{accession_part[10:12]}-{accession_part[12:18]}"
                            break

            if not cik or not accession_number:
                logger.debug(
                    f"Could not extract CIK or accession number from URL: {filing_url}"
                )
                return filing_url

            # Filing date: prefer the authoritative value from the SEC API.
            # The accession is ``{filer}-{YY}-{serial}``; the serial is NOT a
            # date.  A previous regex matched the CIK/accession boundary and
            # produced a bogus year (e.g. 2000 for a 2020 filing), which sent
            # modern filings down the legacy path and falsely reported
            # "no XBRL".  Use the real date, or at worst Jan 1 of the
            # accession's year (the detector only needs pre/post-2019).
            filing_date = self.filing_date
            if not filing_date:
                filing_date = _filing_date_from_accession(accession_number)

            # Use SECURLDetector to find the optimal XBRL file
            logger.debug(
                f"Using SECURLDetector for CIK={cik}, Accession={accession_number}"
            )
            detected_urls = self.url_detector.detect_filing_urls(
                cik, accession_number, filing_date or ""
            )

            if detected_urls and isinstance(detected_urls, dict):
                xbrl_url = detected_urls.get("xbrl_url")

                # Store the full ordered candidate list for fallback use in extract_financial_statements
                self._xbrl_candidates = [
                    u
                    for u in detected_urls.get("xbrl_candidates", [])
                    if isinstance(u, str)
                ]

                # If the detector resolved a real XBRL instance, use it directly.
                if (
                    xbrl_url
                    and isinstance(xbrl_url, str)
                    and not self.url_detector.is_txt_fallback(detected_urls)
                ):
                    logger.info(
                        f"✅ SECURLDetector found optimal XBRL file: {xbrl_url}"
                    )
                    return xbrl_url

                # No real XBRL instance in this accession (only the .txt fallback).
                # This is the 2009-2012 grace-period pattern: the readable 10-Q/10-K was
                # filed first and the XBRL exhibits arrived in a separate /A amendment.
                # Try to recover the XBRL from the companion amendment.
                logger.info(
                    f"No XBRL instance in accession {accession_number}; "
                    f"checking for a companion amendment (10-Q/A, 10-K/A) with XBRL..."
                )
                amendment_xbrl_url = self.url_detector.find_amendment_xbrl_url(
                    cik, accession_number
                )
                if amendment_xbrl_url:
                    return amendment_xbrl_url

                if self.url_detector.unread:
                    # the SEC did not answer: whether there is XBRL is not known (D-341)
                    self._xbrl_unreachable = True
                    return filing_url

                # No real XBRL instance and no companion amendment with XBRL: this filing
                # genuinely has no XBRL (e.g. pre-2012 filings that predate the XBRL mandate).
                # Signal the caller so it can skip cleanly instead of attempting a doomed parse.
                self._no_xbrl_available = True

                if xbrl_url and isinstance(xbrl_url, str):
                    logger.warning(
                        f"No XBRL found for {accession_number} (and no companion amendment); "
                        f"this filing appears to predate XBRL"
                    )
                    return xbrl_url

                logger.warning(
                    f"SECURLDetector returned no xbrl_url, using original URL: {filing_url}"
                )
                return filing_url
            else:
                logger.warning(
                    f"SECURLDetector returned unexpected result, using original URL: {filing_url}"
                )
                return filing_url

        except Exception as e:
            logger.error(f"Error in URL resolution: {e}")
            logger.debug(f"Falling back to original URL: {filing_url}")
            return filing_url

    def extract_financial_statements(
        self, filing_url: str, filing_form_type: Optional[str] = None
    ) -> Dict[str, Any]:
        """Extract all financial statements with hierarchical structure and enhanced dimensional support"""

        start_time = time.time()
        if filing_form_type:
            self.target_form_type = filing_form_type
            self.filing_form_type = filing_form_type
        else:
            self.filing_form_type = self.target_form_type

        try:
            # Intelligently resolve the optimal XBRL URL
            optimal_url = self._resolve_optimal_xbrl_url(filing_url)

            if self._xbrl_unreachable:
                logger.warning(
                    f"The SEC did not list the files of {filing_url}; not read"
                )
                return {
                    "filing_info": {"original_url": filing_url},
                    "statements": {},
                    "xbrl_unreachable": True,
                    "discovered_taxonomies": [],
                    "processing_time": time.time() - start_time,
                }

            # If resolution determined this filing genuinely has no XBRL (pre-XBRL era,
            # no instance in the accession and no companion amendment), skip the doomed
            # Arelle load and return a clear signal for the caller.
            if getattr(self, "_no_xbrl_available", False):
                logger.warning(
                    f"⏭️  No XBRL data available for filing at {filing_url} "
                    f"(predates XBRL or no XBRL exhibits filed); skipping extraction"
                )
                return {
                    "filing_info": {"original_url": filing_url},
                    "statements": {},
                    "no_xbrl_available": True,
                    "discovered_taxonomies": [],
                    "processing_time": time.time() - start_time,
                }

            # Load XBRL document, trying each validated candidate in priority order
            # until one produces actual facts.  Most filings need only the first try;
            # the fallback handles cases like WFC 10-K where the primary .htm is a
            # narrative document and the data lives in the _htm.xml extracted instance.
            candidates_to_try = list(getattr(self, "_xbrl_candidates", []))
            # Ensure the resolved optimal_url is always the first candidate tried
            if optimal_url not in candidates_to_try:
                candidates_to_try.insert(0, optimal_url)

            modelXbrl = None
            used_url = optimal_url
            for attempt, candidate_url in enumerate(candidates_to_try):
                logger.debug(
                    f"Loading XBRL document (attempt {attempt + 1}/{len(candidates_to_try)}): {candidate_url}"
                )
                # Transient SEC failures (503/network) are common on long
                # backfills; retry before abandoning a candidate. Note: Arelle
                # often returns a partial ModelXbrl (with 0 facts or 0
                # presentation relationships) when a companion .xsd/_pre.xml
                # returns HTTP 503, so treat those as retryable too.
                model = None
                _last_has_io_err = False
                for _retry in range(3):
                    try:
                        model = self.model_manager.load(candidate_url)
                    except Exception as load_exc:  # noqa: BLE001
                        logger.warning(
                            f"   Arelle load error ({load_exc}) for {candidate_url}"
                        )
                        model = None
                    if model:
                        _facts = len(model.facts) if hasattr(model, "facts") else 0
                        _pres_rels = 0
                        try:
                            _pres_rels = len(
                                model.relationshipSet(
                                    XbrlConst.parentChild
                                ).modelRelationships
                            )
                        except Exception:
                            _pres_rels = 0
                        _errs = " ".join(
                            str(e) for e in (getattr(model, "errors", None) or [])
                        )
                        _has_io_err = any(
                            tok in _errs
                            for tok in (
                                "IOerror",
                                "503",
                                "Service Unavailable",
                                "timed out",
                                "certificate",
                                "URLError",
                                "SSL",
                            )
                        )
                        _last_has_io_err = _has_io_err
                        if _facts > 0 and _pres_rels > 0 and not _has_io_err:
                            break
                        if _retry < 2:
                            logger.warning(
                                f"   ⚠️  Incomplete Arelle load for {candidate_url.split('/')[-1]} "
                                f"(facts={_facts}, pres_rels={_pres_rels}, io_err={_has_io_err}); "
                                f"retrying ({_retry + 1}/2)..."
                            )
                            try:
                                self.model_manager.close(model)
                            except Exception:
                                pass
                            model = None
                            time.sleep(2.0 * (_retry + 1))
                            continue
                        break
                    if _retry < 2:
                        time.sleep(2.0 * (_retry + 1))
                if not model:
                    logger.warning(f"   Arelle failed to load: {candidate_url}")
                    continue
                fact_count = len(model.facts) if hasattr(model, "facts") else -1
                if fact_count == 0 and (
                    _last_has_io_err or attempt < len(candidates_to_try) - 1
                ):
                    logger.warning(
                        f"   ⚠️  {candidate_url.split('/')[-1]} loaded with 0 facts "
                        f"(io_err={_last_has_io_err}) — skipping candidate..."
                    )
                    try:
                        self.model_manager.close(model)
                    except Exception:
                        pass
                    continue
                modelXbrl = model
                used_url = candidate_url
                if attempt > 0:
                    logger.info(
                        f"   ✅ Fallback candidate succeeded: {candidate_url.split('/')[-1]} "
                        f"({fact_count} facts)"
                    )
                break

            if not modelXbrl:
                raise Exception("Failed to load XBRL filing from any candidate")

            if used_url != optimal_url:
                logger.info(f"🔄 Using fallback XBRL source: {used_url}")

            # Store modelXbrl reference for use in dimensional extraction
            self.current_model = modelXbrl

            # Reset dimensional enhancement cache for new filing
            if hasattr(self, "_dimensional_enhancement_completed"):
                delattr(self, "_dimensional_enhancement_completed")
            if hasattr(self, "_enhanced_dimensional_results"):
                delattr(self, "_enhanced_dimensional_results")

            # Discover available taxonomies
            self._discover_taxonomies(modelXbrl)

            # Extract filing information
            filing_info = self._extract_filing_info(modelXbrl)
            filing_info["resolved_url"] = used_url  # Track which URL was actually used
            filing_info["original_url"] = filing_url  # Track original input URL
            self.filing_info = filing_info

            # Extract dimensional analysis summary
            dimensional_summary = self._extract_dimensional_analysis_summary(modelXbrl)
            filing_info["dimensional_analysis"] = dimensional_summary

            # Extract each financial statement
            statements = {}

            # Find financial statement presentation roles using flexible approach
            statement_roles = self._identify_statement_roles_flexible(modelXbrl)

            logger.info(f"Identified {len(statement_roles)} statement roles:")
            for role_uri, role_info in statement_roles.items():
                logger.info(f"  - {role_info['statement_type']}: {role_uri[:80]}...")

            for role_uri, role_info in statement_roles.items():
                # Get role-specific presentation relationships
                # Use role_info['role_uri'] instead of role_uri because for income_statement,
                # the dict key is synthetic (role_uri + '_income') but we need the actual XBRL role URI
                actual_role_uri = role_info["role_uri"]
                logger.info(
                    f"🔍 Processing role for {role_info['statement_type']}: dict_key={role_uri[:80]}, actual_uri={actual_role_uri[:80]}"
                )
                role_pres_rel_set = modelXbrl.relationshipSet(
                    XbrlConst.parentChild, actual_role_uri
                )

                # Extract hierarchical structure
                statement_hierarchy = self._extract_statement_hierarchy(
                    modelXbrl, role_pres_rel_set, role_info
                )
                logger.info(
                    f"📊 Extracted hierarchy for {role_info['statement_type']}: {len(statement_hierarchy)} items"
                )

                for companion_uri in role_info.get("companion_roles") or []:
                    # parenthetical role of this statement: its lines join the statement
                    present = _concept_names(statement_hierarchy)
                    companion_rels = modelXbrl.relationshipSet(
                        XbrlConst.parentChild, companion_uri
                    )
                    for root in self._extract_statement_hierarchy(
                        modelXbrl, companion_rels, role_info
                    ):
                        _merge_companion_root(statement_hierarchy, root, present)

                statements[role_info["statement_type"]] = {
                    "role_uri": actual_role_uri,
                    "description": role_info["description"],
                    "hierarchy": statement_hierarchy,
                    "taxonomy_info": role_info.get("taxonomy_info", {}),
                }

            processing_time = time.time() - start_time

            # Add missing dimensional concepts to statements if enhanced extraction was performed
            missing_dimensional_concepts = []
            if (
                hasattr(self, "_enhanced_dimensional_results")
                and self._enhanced_dimensional_results
                and "missing_concept_line_items" in self._enhanced_dimensional_results
            ):
                missing_dimensional_concepts = self._enhanced_dimensional_results[
                    "missing_concept_line_items"
                ]

                # Create a special section for missing dimensional concepts
                if missing_dimensional_concepts:
                    statements["missing_dimensional_concepts"] = {
                        "role_uri": "enhanced_discovery",
                        "description": "Concepts with dimensional data not found in standard presentation relationships",
                        "hierarchy": missing_dimensional_concepts,
                        "taxonomy_info": {
                            "source": "enhanced_dimensional_extraction",
                            "discovery_note": "These concepts contain dimensional data but were not included in standard financial statement presentations",
                        },
                    }

            # Step 2a metrics: surface how much data lives outside the presentation
            # tree so coverage gains from the segment/disclosure capture are visible.
            if missing_dimensional_concepts:
                _facts_total = sum(
                    li.get("fact_count", 0) for li in missing_dimensional_concepts
                )
                _with_values = sum(
                    1
                    for li in missing_dimensional_concepts
                    if li.get("value") is not None
                )
                _dim_facts = sum(
                    li.get("dimensional_fact_count", 0)
                    for li in missing_dimensional_concepts
                )
                logger.info(
                    f"📈 Outside-presentation discovery: {len(missing_dimensional_concepts)} concepts "
                    f"({_with_values} with primary values), {_facts_total} total facts "
                    f"({_dim_facts} dimensional) captured for segment/disclosure storage"
                )

            result = {
                "filing_info": filing_info,
                "statements": statements,
                "discovered_taxonomies": list(self.discovered_taxonomies),
                "processing_time": processing_time,
            }

            # Add enhanced dimensional results summary if available
            if (
                hasattr(self, "_enhanced_dimensional_results")
                and self._enhanced_dimensional_results
            ):
                result["enhanced_extraction_summary"] = {
                    "total_enhanced_facts": len(
                        self._enhanced_dimensional_results.get("enhanced_facts", [])
                    ),
                    "missing_concepts_discovered": len(missing_dimensional_concepts),
                    "dimensional_structure_discovered": bool(
                        self._enhanced_dimensional_results.get("dimensional_structure")
                    ),
                    "missing_analysis_performed": bool(
                        self._enhanced_dimensional_results.get("missing_analysis")
                    ),
                }

            return result

        except Exception as e:
            raise Exception(f"Extraction failed: {str(e)}")
        finally:
            # Clean up model reference
            self.current_model = None

    def _discover_taxonomies(self, modelXbrl):
        """Discover available taxonomies in the filing with support for older versions (2009-2013)"""

        # Track taxonomy years for older filing detection
        taxonomy_years = set()

        # Check concepts to identify taxonomies
        for concept in modelXbrl.qnameConcepts.values():
            if hasattr(concept, "qname") and concept.qname:
                namespace = concept.qname.namespaceURI
                if namespace:
                    namespace_lower = namespace.lower()  # Case-insensitive matching

                    # Extract taxonomy identifier from namespace with case-insensitive matching
                    if "us-gaap" in namespace_lower:
                        self.discovered_taxonomies.add("us-gaap")
                    elif "ifrs" in namespace_lower:
                        self.discovered_taxonomies.add("ifrs-full")
                    elif "dei" in namespace_lower:
                        self.discovered_taxonomies.add("dei")
                    elif "srt" in namespace_lower:
                        self.discovered_taxonomies.add("srt")
                    elif "country" in namespace_lower:
                        self.discovered_taxonomies.add("country")
                    elif "invest" in namespace_lower:
                        self.discovered_taxonomies.add("invest")
                    # Add custom/company-specific taxonomies
                    elif any(
                        indicator in namespace_lower
                        for indicator in ["extension", "company", "custom"]
                    ):
                        self.discovered_taxonomies.add("company-extension")

                    # Extract year from namespace for version tracking (e.g., /2009-01-31, /2010/, /2013/)
                    year_match = re.search(r"/(\d{4})[/-]", namespace)
                    if year_match:
                        taxonomy_years.add(int(year_match.group(1)))

        # Log taxonomy information for debugging older filings
        if taxonomy_years:
            min_year = min(taxonomy_years)
            max_year = max(taxonomy_years)
            logger.debug(
                f"Discovered taxonomies: {', '.join(self.discovered_taxonomies)}"
            )
            logger.debug(f"Taxonomy years detected: {min_year}-{max_year}")

            # Flag if this is an older filing (pre-2015) for special handling
            if min_year < 2015:
                logger.debug(
                    f"⚠ Older taxonomy detected ({min_year}) - applying relaxed extraction rules"
                )
                self.is_older_filing = True
        else:
            logger.debug(
                f"Discovered taxonomies: {', '.join(self.discovered_taxonomies)}"
            )

    def _extract_filing_info(self, modelXbrl) -> Dict[str, Any]:
        """Extract comprehensive filing information with flexible taxonomy support and primary period detection"""

        entity_info = {}
        primary_period_info = {}

        # Flexible entity mapping supporting multiple taxonomies
        entity_mapping = {
            "entity_name": [
                "EntityRegistrantName",
                "EntityPublicName",
                "NameOfReportingEntityOrOtherMeansOfIdentification",
            ],
            "entity_cik": ["EntityCentralIndexKey", "EntityIdentifier"],
            "document_type": ["DocumentType", "TypeOfReportingEntityDocumentType"],
            "document_period_end": ["DocumentPeriodEndDate", "PeriodEnd"],
            "fiscal_year": ["DocumentFiscalYearFocus", "FiscalYear"],
            "fiscal_period": ["DocumentFiscalPeriodFocus", "FiscalPeriod"],
            "currency": [
                "ReportingCurrencyISO",
                "FunctionalCurrency",
                "ReportingCurrency",
            ],
        }

        # Use centralized entity extraction (DRY principle)
        from gotham.domain.periods.fiscal_year_extractor import (
            EntityInformationExtractor,
        )

        entity_info = EntityInformationExtractor.extract_entity_info(
            modelXbrl, entity_mapping, self.company_info
        )

        # Extract primary period information directly from XBRL contexts
        primary_period_info = self._extract_primary_period_from_contexts(
            modelXbrl, entity_info
        )

        # Safely extract document URI (modelDocument can be None in some cases)
        document_uri = None
        if hasattr(modelXbrl, "modelDocument") and modelXbrl.modelDocument is not None:
            document_uri = modelXbrl.modelDocument.uri

        return {
            "document_uri": document_uri,
            "entity_info": entity_info,
            "primary_period_info": primary_period_info,
            "discovered_taxonomies": list(self.discovered_taxonomies),
        }


# Enhanced usage functions
