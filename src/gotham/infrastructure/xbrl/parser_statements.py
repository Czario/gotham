"""``FlexibleXBRLExtractor`` statement roles, classification, presentation hierarchy, calculations and stats (F10, D-139).

Methods moved verbatim from ``parser.py``; the extractor class there
combines this mixin with the others.
"""

import logging
from typing import Dict, List, Optional, Any, Set


# The Arelle log filter is shared (C11f, D-66).


logger = logging.getLogger(__name__)

# The arelle-release package is the canonical Arelle installation; no manual path needed.


# Import SEC URL Detector for intelligent XBRL file discovery

from arelle import XbrlConst


from gotham.domain.statements.column_dates import column_date, is_other_date
from gotham.domain.concepts.row_identity import member_owner
from gotham.domain.statements.components import (
    decompose,
    is_income_result,
    is_reconciliation_concept,
    latest_reported_period,
)
from gotham.domain.statements.printed_members import (
    MemberFact,
    sums_of_printed_members,
)
from gotham.infrastructure.xbrl.parser_models import (
    ExtractorMixinBase,
    DimensionalContext,
    FinancialLineItem,
)


class StatementMixin(ExtractorMixinBase):
    """Mixin of ``FlexibleXBRLExtractor``: statement roles, classification, presentation hierarchy, calculations and stats."""

    def _identify_statement_roles_flexible(
        self, modelXbrl
    ) -> Dict[str, Dict[str, str]]:
        """Flexible statement role identification supporting multiple taxonomies"""

        identified_roles = {}
        parenthetical_roles: List[str] = []

        # Dynamic concept discovery based on available taxonomies
        key_concepts = self._build_flexible_concept_patterns(modelXbrl)

        # Get all presentation roles and analyze them
        for role_uri, role_type_list in modelXbrl.roleTypes.items():
            if not role_type_list:
                continue

            role_type = role_type_list[0]

            # Some companies (e.g. Boeing pre-2018) declare roleType elements in their XSD
            # without a <link:definition> child element.  In that case fall back to deriving a
            # human-readable description from the URI path segment using CamelCase splitting.
            if hasattr(role_type, "definition") and role_type.definition:
                role_desc = role_type.definition.lower()
            else:
                # Extract last path segment: ".../role/CondensedConsolidatedStatementsOfOperations"
                # → "condensed consolidated statements of operations"
                uri_segment = role_uri.rstrip("/").rsplit("/", 1)[-1]
                # Split CamelCase: "CondensedConsolidatedStatementsOfOperations" → individual words
                import re as _re

                words = _re.sub(r"([A-Z])", r" \1", uri_segment).strip().lower()
                role_desc = words
                logger.debug(
                    f"No definition for role {role_uri!r} — derived desc: {role_desc!r}"
                )

            # More flexible filtering - don't be too restrictive
            exclude_patterns = [
                "detail",
                "parenthetical",
                "disclosure",
                "policy",
                "table",
                "schedule",
                "note",
                "footnote",
                "supplemental",
                "additional",
            ]

            hits = [exclude for exclude in exclude_patterns if exclude in role_desc]
            # "Balance Sheets (Parenthetical)" carries share counts by class of
            # stock and similar; it is kept as part of the balance sheet (D-190)
            is_parenthetical = hits == ["parenthetical"]
            if hits and not is_parenthetical:
                continue

            # Get presentation relationship set for this role
            pres_rel_set = modelXbrl.relationshipSet(XbrlConst.parentChild, role_uri)
            if not pres_rel_set:
                continue

            # Collect all concepts in this presentation tree
            all_concepts_in_role = set()

            def collect_concepts(concept):
                if concept is not None and hasattr(concept, "qname"):
                    all_concepts_in_role.add(str(concept.qname))
                    child_rels = pres_rel_set.fromModelObject(concept)
                    for child_rel in child_rels:
                        if hasattr(child_rel, "toModelObject"):
                            collect_concepts(child_rel.toModelObject)

            # Start from root concepts
            root_concepts = pres_rel_set.rootConcepts
            for root_concept in root_concepts:
                collect_concepts(root_concept)

            # Determine statement type using flexible pattern matching
            statement_match = self._classify_statement_type(
                role_desc, all_concepts_in_role, key_concepts
            )

            if statement_match and is_parenthetical:
                if statement_match["type"] == "balance_sheet":
                    parenthetical_roles.append(role_uri)
                continue

            if statement_match:
                statement_type = statement_match["type"]
                # "Statements of Comprehensive Loss" reads like an income statement;
                # the one with revenue or operating income, then the one not named
                # comprehensive, is the income statement (D-280)
                income_rank = (0, 0)
                if statement_type == "income_statement":
                    core = any(
                        p["concept"] in all_concepts_in_role
                        and "ProfitLoss" not in p["concept"]
                        for p in key_concepts.get("income_statement", [])
                    )
                    income_rank = (int(not core), int("comprehensive" in role_desc))

                # Special handling: If this is comprehensive_income, also create an income_statement
                # Many companies report a single "Statement of Comprehensive Income" that includes
                # both traditional income statement items AND other comprehensive income
                if statement_type == "comprehensive_income":
                    # Check if this also has core income statement concepts.
                    # Exclude NetIncomeLoss/ProfitLoss because these appear in BOTH the
                    # separate "Statements of Comprehensive Income" AND the "Statements of
                    # Operations" — they are not exclusive to the income statement.
                    # Only Revenues, GrossProfit, OperatingIncomeLoss etc. are exclusive.
                    # Using NetIncomeLoss here causes companies like Boeing (which present a
                    # separate Operations statement + a separate Comprehensive Income statement)
                    # to have their Comprehensive Income role incorrectly treated as the
                    # income_statement, blocking the real Operations statement from being used.
                    income_concepts = key_concepts.get("income_statement", [])
                    _exclusive_income_concepts = [
                        p
                        for p in income_concepts
                        if not any(
                            shared in p["concept"]
                            for shared in ("NetIncomeLoss", "ProfitLoss")
                        )
                    ]
                    has_income_concepts = any(
                        pattern["concept"] in all_concepts_in_role
                        for pattern in _exclusive_income_concepts
                    )

                    logger.debug(
                        f"Comprehensive income statement found. Has income concepts: {has_income_concepts}"
                    )
                    logger.debug(
                        f"Checking {len(_exclusive_income_concepts)} exclusive income concept patterns against {len(all_concepts_in_role)} role concepts"
                    )

                    if has_income_concepts:
                        # Create an income_statement entry if it doesn't exist
                        income_exists = any(
                            role["statement_type"] == "income_statement"
                            for role in identified_roles.values()
                        )
                        logger.info(
                            f"✅ Creating income_statement from comprehensive_income role. Income exists: {income_exists}"
                        )
                        if not income_exists:
                            # Add income_statement with same role but different type.
                            # Mark as synthesized so a real Operations/Earnings role can
                            # always override it if encountered later.
                            identified_roles[role_uri + "_income"] = {
                                "statement_type": "income_statement",
                                "description": role_type.definition,
                                "role_uri": role_uri,  # Use same role URI
                                "priority": statement_match["priority"]
                                - 5,  # Slightly higher priority
                                "taxonomy_info": statement_match["taxonomy_info"],
                                "synthesized": True,  # Flag: derived from comprehensive_income role
                            }
                            logger.info(
                                f"✅ Added income_statement role: {role_uri}_income"
                            )

                # Avoid duplicates by preferring primary statements
                if statement_type in [
                    role["statement_type"] for role in identified_roles.values()
                ]:
                    # Check if this one is more primary
                    existing_role = next(
                        r
                        for r in identified_roles.values()
                        if r["statement_type"] == statement_type
                    )
                    # A real (non-synthesized) role always beats a synthesized one,
                    # regardless of priority numbers
                    existing_is_synthesized = existing_role.get("synthesized", False)
                    if not existing_is_synthesized:
                        rank = (*income_rank, statement_match["priority"])
                        if rank >= (
                            *existing_role.get("income_rank", (0, 0)),
                            existing_role.get("priority", 100),
                        ):
                            continue
                        identified_roles = {
                            k: v
                            for k, v in identified_roles.items()
                            if v is not existing_role
                        }
                    # If existing is synthesized and new is real, fall through to replace it
                    if existing_is_synthesized and statement_match.get(
                        "synthesized", False
                    ):
                        # Both synthesized — keep higher priority (lower number)
                        if statement_match["priority"] >= existing_role.get(
                            "priority", 100
                        ):
                            continue
                    # Remove the old synthesized entry so the real one can be added below
                    if existing_is_synthesized:
                        old_key = next(
                            k
                            for k, v in identified_roles.items()
                            if v["statement_type"] == statement_type
                        )
                        del identified_roles[old_key]
                        logger.info(
                            f"♻️  Replacing synthesized income_statement with real role: {role_uri[:80]}"
                        )

                identified_roles[role_uri] = {
                    "statement_type": statement_type,
                    "description": role_type.definition,
                    "role_uri": role_uri,
                    "priority": statement_match["priority"],
                    "income_rank": income_rank,
                    "taxonomy_info": statement_match["taxonomy_info"],
                }

        balance = next(
            (
                r
                for r in identified_roles.values()
                if r["statement_type"] == "balance_sheet"
            ),
            None,
        )
        if balance is not None and parenthetical_roles:
            balance["companion_roles"] = parenthetical_roles
        return identified_roles

    def _build_flexible_concept_patterns(
        self, modelXbrl
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Build flexible concept patterns based on discovered taxonomies"""

        patterns = {
            "balance_sheet": [],
            "income_statement": [],
            "comprehensive_income": [],
            "cash_flow": [],
            "equity_changes": [],
        }

        # Get all available concepts
        available_concepts = set()
        for concept in modelXbrl.qnameConcepts.values():
            if hasattr(concept, "qname"):
                available_concepts.add(str(concept.qname))

        # Define patterns for different taxonomies
        taxonomy_patterns = {
            "us-gaap": {
                "balance_sheet": [
                    "Assets",
                    "Liabilities",
                    "StockholdersEquity",
                    "AssetsCurrent",
                ],
                # Include all revenue concept variants used across ASC 606 transition (2018) so
                # that a combined "Operations and Comprehensive Income" statement is correctly
                # detected as containing income concepts regardless of the era.
                # SalesRevenueNet was retired in 2018; RevenueFromContractWithCustomer replaced it.
                "income_statement": [
                    "Revenues",
                    "SalesRevenueNet",
                    "SalesRevenueGoodsNet",
                    "RevenueFromContractWithCustomerExcludingAssessedTax",
                    "RevenueFromContractWithCustomerIncludingAssessedTax",
                    "OperatingIncomeLoss",
                    "GrossProfit",
                    "CostOfGoodsAndServicesSold",
                    "CostOfRevenue",
                ],
                "comprehensive_income": [
                    "ComprehensiveIncomeNetOfTax",
                    "OtherComprehensiveIncomeLossNetOfTax",
                    "OtherComprehensiveIncomeLoss",
                    "ComprehensiveIncome",
                    "AccumulatedOtherComprehensiveIncomeLoss",
                ],
                "cash_flow": [
                    "CashAndCashEquivalentsAtCarryingValue",
                    "NetCashProvidedByUsedInOperatingActivities",
                ],
                "equity_changes": [
                    "StockholdersEquity",
                    "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
                    "RetainedEarningsAccumulatedDeficit",
                ],
            },
            "ifrs-full": {
                "balance_sheet": ["Assets", "Liabilities", "Equity", "CurrentAssets"],
                "income_statement": [
                    "Revenue",
                    "ProfitLoss",
                    "OperatingExpense",
                    "GrossProfit",
                ],
                "comprehensive_income": [
                    "ComprehensiveIncome",
                    "OtherComprehensiveIncome",
                    "ComponentsOfOtherComprehensiveIncome",
                ],
                "cash_flow": [
                    "CashAndCashEquivalents",
                    "CashFlowsFromUsedInOperatingActivities",
                ],
                "equity_changes": ["Equity", "RetainedEarnings"],
            },
            "dei": {
                "balance_sheet": ["Assets", "Liabilities"],
                "income_statement": ["Revenue"],
                "cash_flow": ["CashAndCashEquivalents"],
                "equity_changes": ["Equity"],
            },
        }

        # Build patterns based on available taxonomies
        for taxonomy in self.discovered_taxonomies:
            if taxonomy in taxonomy_patterns:
                for statement_type, concepts in taxonomy_patterns[taxonomy].items():
                    for concept in concepts:
                        # Find matching concepts with different namespace prefixes
                        matching_concepts = [
                            c for c in available_concepts if concept in c
                        ]
                        for match in matching_concepts:
                            patterns[statement_type].append(
                                {
                                    "concept": match,
                                    "taxonomy": taxonomy,
                                    "weight": 1.0,
                                    "pattern": concept,
                                }
                            )

        return patterns

    def _classify_statement_type(
        self,
        role_desc: str,
        concepts_in_role: Set[str],
        key_concepts: Dict[str, List[Dict[str, Any]]],
    ) -> Optional[Dict[str, Any]]:
        """Classify statement type using flexible pattern matching with role description priority"""

        best_match = None
        best_score = 0

        # Exclusive income concepts: present in Operations but NOT in a pure CI statement.
        # We check these BEFORE the role description match so that a combined role description
        # like "Consolidated Statements of Operations and Other Comprehensive Income" (which
        # contains "comprehensive income") is correctly kept as income_statement when it
        # also contains revenue/gross-profit/operating-income concepts.
        _exclusive_income_patterns = [
            p
            for p in key_concepts.get("income_statement", [])
            if not any(
                shared in p["concept"]
                for shared in ("NetIncomeLoss", "ProfitLoss", "ComprehensiveIncome")
            )
        ]
        role_has_exclusive_income = any(
            p["concept"] in concepts_in_role for p in _exclusive_income_patterns
        )

        # First, check for strong role description matches - these should take priority
        # Order matters! Check more specific patterns first to avoid false matches.
        # EXCEPTION: if the role contains exclusive income concepts AND "comprehensive income"
        # is in the description, treat it as income_statement (combined presentation).
        desc_patterns = [
            ("comprehensive_income", ["comprehensive income"]),
            (
                "balance_sheet",
                ["balance sheet", "statement of financial position", "position"],
            ),
            ("cash_flow", ["cash flow", "cash flows"]),
            (
                "equity_changes",
                ["equity", "stockholders", "shareholders", "changes in equity"],
            ),
            (
                "income_statement",
                ["income", "operations", "earnings", "profit", "loss"],
            ),  # Keep income last due to broad match
        ]

        # Check for exact role description matches first (highest priority)
        for statement_type, patterns in desc_patterns:
            for pattern in patterns:
                if pattern in role_desc:
                    # If this would be classified as comprehensive_income but the role also
                    # has exclusive income concepts (Revenue, GrossProfit, OperatingIncomeLoss),
                    # it is a combined "Operations and Comprehensive Income" statement.
                    # Classify it as income_statement so that the revenue/profit data is not lost.
                    effective_type = statement_type
                    if (
                        statement_type == "comprehensive_income"
                        and role_has_exclusive_income
                    ):
                        effective_type = "income_statement"
                        logger.debug(
                            f"Combined income+CI role detected ('{role_desc[:60]}'): "
                            f"classifying as income_statement instead of comprehensive_income"
                        )

                    priority = 50  # Default priority
                    if "consolidated" in role_desc:
                        priority -= 20  # Higher priority (lower number)
                    if "combined" in role_desc:
                        priority -= 10
                    if "parenthetical" in role_desc:
                        priority += 30  # Lower priority

                    return {
                        "type": effective_type,
                        "score": 100.0,  # Very high score for role description match
                        "priority": priority,
                        "taxonomy_info": {
                            "primary_taxonomy": "role-based",
                            "all_taxonomies": ["role-based"],
                        },
                    }

        # If no strong role description match, fall back to concept-based scoring
        # Special handling: Check for comprehensive income concepts first as they should override income statement
        comprehensive_concepts = key_concepts.get("comprehensive_income", [])
        has_comprehensive_concepts = any(
            pattern["concept"] in concepts_in_role for pattern in comprehensive_concepts
        )

        if has_comprehensive_concepts:
            # If we have comprehensive income concepts, prioritize comprehensive_income classification
            score = 0
            taxonomy_matches = []
            for pattern in comprehensive_concepts:
                if pattern["concept"] in concepts_in_role:
                    score += (
                        pattern["weight"] * 2.0
                    )  # Give extra weight to comprehensive income concepts
                    taxonomy_matches.append(pattern["taxonomy"])

            if score > 0:
                priority = 50  # Default priority
                if "consolidated" in role_desc:
                    priority -= 20  # Higher priority (lower number)
                if "combined" in role_desc:
                    priority -= 10
                if "parenthetical" in role_desc:
                    priority += 30  # Lower priority

                return {
                    "type": "comprehensive_income",
                    "score": score,
                    "priority": priority,
                    "taxonomy_info": {
                        "primary_taxonomy": taxonomy_matches[0]
                        if taxonomy_matches
                        else "unknown",
                        "all_taxonomies": list(set(taxonomy_matches)),
                    },
                }

        # Regular concept-based scoring for other statement types
        for statement_type, concept_patterns in key_concepts.items():
            score = 0
            taxonomy_matches = []

            # Score based on concept presence (but with lower weights)
            for pattern in concept_patterns:
                if pattern["concept"] in concepts_in_role:
                    score += pattern["weight"] * 0.5  # Reduce concept weight
                    taxonomy_matches.append(pattern["taxonomy"])

            # Priority scoring (prefer primary statements)
            priority = 50  # Default priority
            if "consolidated" in role_desc:
                priority -= 20  # Higher priority (lower number)
            if "combined" in role_desc:
                priority -= 10
            if "parenthetical" in role_desc:
                priority += 30  # Lower priority

            if score > best_score and score > 0:
                best_score = score
                best_match = {
                    "type": statement_type,
                    "score": score,
                    "priority": priority,
                    "taxonomy_info": {
                        "primary_taxonomy": taxonomy_matches[0]
                        if taxonomy_matches
                        else "unknown",
                        "all_taxonomies": list(set(taxonomy_matches)),
                    },
                }

        return best_match

    def _extract_statement_hierarchy(
        self, modelXbrl, pres_rel_set, role_info
    ) -> List[FinancialLineItem]:
        """Extract hierarchical structure for a financial statement."""

        # Store statement type for use in fact selection
        self.current_statement_type = role_info.get("statement_type")

        # Note: If this is an income_statement derived from a comprehensive_income statement,
        # we extract the full hierarchy. The income_statement will contain ALL line items including
        # revenue, expenses, net income, and any OCI items. This allows the consumer to decide
        # which items to use. The comprehensive_income statement will have the exact same data.

        # Find root concepts for this role
        root_concepts = pres_rel_set.rootConcepts

        hierarchy = []

        for root_concept in sorted(
            root_concepts, key=lambda c: str(c.qname) if hasattr(c, "qname") else ""
        ):
            root_item = self._build_hierarchy_tree(
                modelXbrl, root_concept, pres_rel_set, level=0
            )
            if root_item:
                hierarchy.append(root_item)

        if self.current_statement_type in ("balance_sheet", "income_statement"):
            self._attach_note_components(
                modelXbrl,
                hierarchy,
                duration=self.current_statement_type == "income_statement",
            )
        self._drop_other_dates(hierarchy)

        return hierarchy

    def _drop_other_dates(self, hierarchy: List[FinancialLineItem]) -> None:
        """Take out figures of another date than the column the filing reports (D-273)."""
        from gotham.domain.periods.fiscal import PeriodParser

        items: List[FinancialLineItem] = []
        todo = list(hierarchy)
        while todo:
            item = todo.pop()
            items.append(item)
            todo.extend(item.children or [])
        balances = self.current_statement_type == "balance_sheet"

        def end_of(period: Any) -> Any:
            # a cash flow statement also shows opening balances: only its flows count
            if not period or (" to " in str(period)) == balances:
                return None
            return PeriodParser.extract_end_date_from_period_string(str(period))

        column = column_date(end_of(i.period) for i in items if i.value is not None)
        if column is None:
            return
        for item in items:
            if item.value is not None and is_other_date(end_of(item.period), column):
                logger.info(
                    "%s has no figure for %s, only for %s: left out",
                    item.concept_name,
                    column.date(),
                    item.period,
                )
                item.value = None
            facts = item.all_dimensional_facts
            if facts:
                item.all_dimensional_facts = [
                    f
                    for f in facts
                    if not is_other_date(end_of(f.get("period")), column)
                ]

    @staticmethod
    def _is_disclosure_role(modelXbrl, role_uri: str) -> bool:
        """A note (``... - Disclosure - ... (Details)``), not a primary statement."""
        for role_type in (getattr(modelXbrl, "roleTypes", {}) or {}).get(role_uri, []):
            if "Disclosure" in (getattr(role_type, "definition", "") or ""):
                return True
        return False

    def _attach_note_components(
        self, modelXbrl, hierarchy, duration: bool = False
    ) -> None:
        """Add the note lines that make up a statement line (D-204, D-215).

        In the note's table the statement line sits beside its parts (PP&E net next
        to gross cost and accumulated depreciation). The parts are the sibling lines
        whose values add up to the statement line at the same date; they become
        children of that line, with their own dimensional members.

        ``duration`` is the income statement: tax by current and deferred, pretax
        income by country, other income by kind. There the parts may sit in
        sub-groups beside the total ("Current:", "Deferred:"), tax rate
        reconciliations are left out, and the sum must hold in two periods.
        """
        face: Dict[str, Any] = {}

        def collect(items):
            for item in items:
                if not item.abstract and item.concept_name:
                    face.setdefault(item.concept_name, item)
                collect(item.children)

        collect(hierarchy)
        if not face:
            return

        def is_late(node) -> bool:
            """The filer's own tag for a balance, declared with a period (D-340)."""
            return (
                not duration
                and getattr(node, "periodType", None) == "duration"
                and getattr(node, "balance", None) is not None
                and member_owner(str(node.qname)) == "own"
            )

        by_concept: Dict[str, List[Any]] = {}
        for fact in modelXbrl.facts:
            try:
                if (
                    fact.concept is not None
                    and fact.context is not None
                    and not fact.context.qnameDims
                    and fact.isNumeric
                    and not fact.isNil
                    and (
                        fact.context.isStartEndPeriod
                        if duration
                        else fact.context.isInstantPeriod or is_late(fact.concept)
                    )
                ):
                    by_concept.setdefault(str(fact.concept.qname), []).append(fact)
            except Exception:  # noqa: BLE001
                continue

        def at_dates(qname: str) -> Dict[Any, float]:
            # a total may be tagged again in the text, rounded: the most precise
            # fact of a period is its value
            out: Dict[Any, float] = {}
            precision: Dict[Any, float] = {}
            for fact in by_concept.get(qname, []):
                try:
                    context = fact.context
                    key = (
                        (context.endDatetime, context.startDatetime)
                        if duration
                        else context.endDatetime
                    )
                    value = float(fact.xValue)
                    decimals = str(getattr(fact, "decimals", None) or "")
                    digits = (
                        float("inf")
                        if decimals.upper() == "INF"
                        else float(decimals or "-inf")
                    )
                    if key not in out or digits > precision[key]:
                        out[key], precision[key] = value, digits
                except (TypeError, ValueError):
                    continue
            return out

        taken = set(face)
        all_roles = modelXbrl.relationshipSet(XbrlConst.parentChild)
        roles = sorted(
            {
                rel.linkrole
                for rel in (all_roles.modelRelationships if all_roles else [])
                if getattr(rel, "linkrole", None)
            }
        )

        def concrete(node) -> bool:
            return (
                node is not None
                and not getattr(node, "isAbstract", False)
                and (
                    getattr(node, "periodType", None)
                    == ("duration" if duration else "instant")
                    or is_late(node)
                )
                and getattr(node, "isMonetary", False)
            )

        def members(group, rel_set) -> list:
            """The lines of a note group; on the income statement with the lines
            of its sub-groups."""
            out, seen = [], set()

            def walk(node) -> None:
                if node in seen:
                    return
                seen.add(node)
                for rel in rel_set.fromModelObject(node):
                    child = rel.toModelObject
                    if concrete(child):
                        if child not in out:
                            out.append(child)
                    elif duration and getattr(child, "isAbstract", False):
                        walk(child)

            walk(group)
            return out

        def attach(parent, found, rel_set) -> None:
            for name, sign, subs in found:
                child = self._build_hierarchy_tree(
                    modelXbrl, nodes[name], rel_set, parent.level + 1
                )
                if not child:
                    continue
                child.children = []  # the arithmetic gives its parts, not the note tree
                child.parent_concept = parent.concept_name
                child.calculations = {
                    **(child.calculations or {}),
                    "is_summation_child": True,
                    "summation_parents": [
                        {
                            "concept": parent.concept_name,
                            "weight": float(sign),
                            "source": "note_components",
                        }
                    ],
                }
                parent.children.append(child)
                taken.add(name)
                attach(child, subs, rel_set)

        for role in roles:
            if not self._is_disclosure_role(modelXbrl, role):
                continue
            rel_set = modelXbrl.relationshipSet(XbrlConst.parentChild, role)
            if not rel_set:
                continue
            # every group in the note that lists a statement line: the line's
            # siblings are the candidates for its parts
            groups = list(
                dict.fromkeys(
                    rel.fromModelObject
                    for rel in rel_set.modelRelationships
                    if rel.fromModelObject is not None
                    and rel.toModelObject is not None
                    and str(rel.toModelObject.qname) in face
                )
            )
            if duration:
                # a total listed inside one of its own sub-groups ("Foreign:") has
                # its parts in the groups around it: the nearest group first
                for group in groups:
                    for rel in rel_set.toModelObject(group):
                        if rel.fromModelObject not in groups:
                            groups.append(rel.fromModelObject)
            for group in groups:
                kids = members(group, rel_set)
                nodes = {str(k.qname): k for k in kids}
                for line in [k for k in kids if str(k.qname) in face]:
                    if str(line.qname) not in face or face[str(line.qname)].children:
                        continue
                    if duration and is_income_result(str(line.qname)):
                        continue
                    dated = at_dates(str(line.qname))
                    pool = {
                        name: at_dates(name)
                        for name in nodes
                        if name not in taken
                        and name != str(line.qname)
                        and not (duration and is_reconciliation_concept(name))
                    }
                    if duration and dated:
                        dated = latest_reported_period(dated, pool)
                    kinds = {n: getattr(k, "balance", None) for n, k in nodes.items()}
                    found = (
                        decompose(
                            dated,
                            pool,
                            min_dates=2 if duration else 1,
                            balances=kinds if duration else None,
                            side=getattr(line, "balance", None),
                            kinds=None if duration else kinds,
                            late=frozenset(n for n, k in nodes.items() if is_late(k)),
                        )
                        if dated and len(pool) >= 2
                        else []
                    )
                    if not found:
                        logger.debug(
                            "note parts of %s in %s do not add up; skipped",
                            line.qname,
                            role,
                        )
                        continue
                    attach(face[str(line.qname)], found, rel_set)

    def _printed_members(self, pres_rel_set) -> Dict[str, Dict[str, Optional[str]]]:
        """``{axis: {member: the member it is under, or None}}`` of one statement."""
        printed: Dict[str, Dict[str, Optional[str]]] = {}

        def walk(node, axis, above, seen):
            for rel in pres_rel_set.fromModelObject(node) or []:
                child = rel.toModelObject
                name = str(getattr(child, "qname", ""))
                if not name or name in seen:
                    continue
                if name.endswith("Axis"):
                    continue
                printed[axis][name] = above
                walk(child, axis, name, seen | {name})

        for rel in getattr(pres_rel_set, "modelRelationships", None) or []:
            node = rel.toModelObject
            name = str(getattr(node, "qname", ""))
            if name.endswith("Axis") and name not in printed:
                printed[name] = {}
                walk(node, name, None, {name})
        return printed

    def _add_up_printed_members(
        self, item: FinancialLineItem, concept, concept_facts, pres_rel_set
    ) -> None:
        """A line the statement gives only by member is the sum of the members it prints,
        in its own period and in the earlier ones (D-289)."""

        def dims(fact):
            return getattr(fact.context, "qnameDims", None) or {}

        facts = [f for f in concept_facts if f.context is not None]
        if (
            item.value is None
            or not facts
            or not getattr(concept, "isMonetary", False)
            or any(not dims(f) for f in facts)
        ):
            return
        printed = self._printed_members(pres_rel_set)
        if not any(printed.values()):
            return
        members = [
            MemberFact(
                item.period,
                {
                    str(axis): str(getattr(dim, "memberQname", None))
                    for axis, dim in dims(fact).items()
                },
                float(str(fact.effectiveValue).replace(",", "")),
            )
            for fact in facts
            if self._period_text(fact) == item.period and fact.xValue is not None
        ]
        members += [
            MemberFact(
                fact["period"],
                {
                    str(info.get("axis_qname")): str(info.get("member_qname"))
                    for info in fact["dimension_details"].values()
                },
                fact["value"],
                fact,
            )
            for fact in item.comparative_dimensional_facts
        ]
        for period, found in sums_of_printed_members(members, printed).items():
            if period == item.period:
                if len(found.facts) > 1:
                    item.value, item.fact_id = found.value, None
                    item.dimensions = []
                continue
            first = found.facts[0].source
            item.comparative_facts.append(
                {
                    **{
                        key: first[key]
                        for key in (
                            "concept",
                            "label",
                            "context_id",
                            "decimals",
                            "unit",
                            "period",
                            "period_type",
                            "start_date",
                            "end_date",
                        )
                    },
                    "value": found.value,
                    "fact_id": first["fact_id"] if len(found.facts) == 1 else None,
                }
            )

    @staticmethod
    def _period_text(fact) -> Optional[str]:
        context = fact.context
        if getattr(context, "isInstantPeriod", False):
            return str(context.instantDatetime)
        if getattr(context, "isStartEndPeriod", False):
            return f"{context.startDatetime} to {context.endDatetime}"
        return None

    def _build_hierarchy_tree(
        self, modelXbrl, concept, pres_rel_set, level=0, visited=None, arc=None
    ):
        """Recursively build hierarchy tree for a concept with enhanced dimensional support.

        ``arc`` is the presentation relationship that placed this node. A
        concept the statement shows twice (cash at the beginning and at the
        end of the period) has one arc per line, each with its own preferred
        label, so the label and role come from this arc, not the first one.
        """

        if visited is None:
            visited = set()

        if concept in visited:
            return None  # Avoid circular references

        visited.add(concept)

        # Get concept information with proper null checking
        concept_name = str(concept.qname) if hasattr(concept, "qname") else str(concept)

        label = (
            concept.label()
            if hasattr(concept, "label") and concept.label()
            else (
                concept.name
                if hasattr(concept, "name")
                else concept_name.split(":")[-1]
            )
        )

        # Find facts for this concept using exact qname matching
        concept_facts = []
        if hasattr(concept, "qname"):
            concept_facts = [
                f for f in modelXbrl.facts if f.concept.qname == concept.qname
            ]

        # Enhanced fact processing for dimensional data with comprehensive extraction
        all_dimensional_facts = self._extract_dimensional_facts_comprehensive(
            modelXbrl, concept, concept_facts
        )
        # Cross-tag Revenue & Cost-of-Revenue disaggregation harvester:
        # Companies often report Revenues on the income statement under one tag
        # (e.g. us-gaap:Revenues) while tagging Note 2 Disaggregation of Revenue or
        # Note 14 Segment Reporting under a sibling tag (e.g.
        # us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax), and similarly
        # for CostOfRevenue vs CostOfGoodsAndServicesSold. Harvest all sibling
        # dimensional breakdowns so zero XBRL revenue/COGS dimensions are missed.
        all_dimensional_facts = self._harvest_sibling_revenue_cost_dimensions(
            modelXbrl, concept_name, label, all_dimensional_facts
        )

        # Select best primary fact
        best_fact = self._select_best_primary_fact(concept_facts)

        # Extract fact values with proper null checking
        value = None
        context_id = None
        unit_id = None
        period = None
        dimensions = []

        if best_fact is not None:
            try:
                # Handle comma-separated numbers from XBRL
                raw_value = best_fact.effectiveValue
                if raw_value:
                    clean_value = str(raw_value).replace(",", "")
                    value = float(clean_value)
                else:
                    value = None
            except (ValueError, TypeError):
                value = None

            context_id = best_fact.contextID
            # Fix FutureWarning: proper element testing
            unit_id = best_fact.unitID if (best_fact.unit is not None) else None

            # Extract period with proper context checking
            if best_fact.context is not None and hasattr(best_fact.context, "period"):
                if (
                    hasattr(best_fact.context, "isInstantPeriod")
                    and best_fact.context.isInstantPeriod
                ):
                    period = str(best_fact.context.instantDatetime)
                elif (
                    hasattr(best_fact.context, "isStartEndPeriod")
                    and best_fact.context.isStartEndPeriod
                ):
                    period = f"{best_fact.context.startDatetime} to {best_fact.context.endDatetime}"

        # Extract dimensional context with proper null checking
        if (
            best_fact is not None
            and best_fact.context is not None
            and hasattr(best_fact.context, "qnameDims")
            and best_fact.context.qnameDims is not None
            and len(best_fact.context.qnameDims) > 0
        ):
            try:
                for dim_qname, dim_value in best_fact.context.qnameDims.items():
                    axis_name = (
                        dim_qname.localName
                        if hasattr(dim_qname, "localName")
                        else str(dim_qname).split(":")[-1]
                    )

                    if (
                        hasattr(dim_value, "isExplicit")
                        and dim_value.isExplicit
                        and hasattr(dim_value, "memberQname")
                    ):
                        member_qname = dim_value.memberQname
                        member_name = (
                            member_qname.localName
                            if hasattr(member_qname, "localName")
                            else str(member_qname).split(":")[-1]
                        )

                        dimensions.append(
                            DimensionalContext(
                                axis=str(dim_qname),
                                member=str(member_qname),
                                label=f"{axis_name}: {member_name}",
                            )
                        )
                    elif (
                        hasattr(dim_value, "isTyped")
                        and dim_value.isTyped
                        and hasattr(dim_value, "typedMember")
                    ):
                        typed_value = getattr(
                            dim_value.typedMember,
                            "textValue",
                            str(dim_value.typedMember),
                        )
                        dimensions.append(
                            DimensionalContext(
                                axis=str(dim_qname),
                                member=typed_value,
                                label=f"{axis_name}: {typed_value}",
                            )
                        )
            except Exception:
                # Skip dimensional context if there's an access issue
                pass

        # Get presentation order and preferred label role from SEC presentation linkbase
        order = 0.0
        preferred_label_role = None
        parent_rels = pres_rel_set.toModelObject(concept)
        if parent_rels:
            order = min(rel.order for rel in parent_rels)
            if arc is not None:
                order = getattr(arc, "order", order)
                parent_rels = [arc]
            for rel in parent_rels:
                pref = getattr(rel, "preferredLabel", None)
                if pref:
                    preferred_label_role = str(pref)
                    try:
                        pref_lbl = concept.label(preferredLabel=pref)
                        if pref_lbl:
                            label = pref_lbl
                    except Exception:
                        pass
                    break

        # Extract comparative prior-period facts (non-dimensional and dimensional)
        comparative_facts: List[Dict[str, Any]] = []
        comparative_dimensional_facts: List[Dict[str, Any]] = []
        try:
            seen_comp_periods: set = set()
            for cf in concept_facts or []:
                if best_fact is not None and cf is best_fact:
                    continue
                if cf.context is None:
                    continue
                cf_period = None
                cf_period_type = None
                cf_start = None
                cf_end = None
                # Read inclusive XML <instant>/<startDate>/<endDate> text when available;
                # Arelle's endDatetime/instantDatetime add +1 day (exclusive midnight),
                # which shifts comparative end dates (e.g. 2024-12-31 -> 2025-01-01).
                xml_instant = None
                xml_start = None
                xml_end = None
                p_elem = getattr(cf.context, "period", None)
                if p_elem is not None and hasattr(p_elem, "__iter__"):
                    for child in p_elem:
                        ctag = str(getattr(child, "tag", "")).split("}")[-1].lower()
                        ctxt = (getattr(child, "text", None) or "").strip()[:10]
                        if len(ctxt) == 10 and ctxt[4] == "-" and ctxt[7] == "-":
                            if ctag == "instant":
                                xml_instant = ctxt
                            elif ctag == "startdate":
                                xml_start = ctxt
                            elif ctag == "enddate":
                                xml_end = ctxt
                if getattr(cf.context, "isInstantPeriod", False):
                    cf_period = str(cf.context.instantDatetime)
                    cf_end = xml_instant or cf.context.instantDatetime
                    cf_period_type = "instant"
                elif getattr(cf.context, "isStartEndPeriod", False):
                    cf_period = (
                        f"{cf.context.startDatetime} to {cf.context.endDatetime}"
                    )
                    cf_start = xml_start or cf.context.startDatetime
                    cf_end = xml_end or cf.context.endDatetime
                    cf_period_type = "duration"
                if not cf_period or cf_period == period:
                    continue
                try:
                    raw_cf = cf.effectiveValue
                    if raw_cf is None or str(raw_cf).strip() == "":
                        continue
                    cf_val = float(str(raw_cf).replace(",", ""))
                except (ValueError, TypeError):
                    continue
                has_dims = bool(getattr(cf.context, "qnameDims", None))
                cf_decimals = (
                    str(cf.decimals)
                    if getattr(cf, "decimals", None) is not None
                    else None
                )
                cf_fact_id = getattr(cf, "id", None)
                if not has_dims:
                    if cf_period not in seen_comp_periods:
                        seen_comp_periods.add(cf_period)
                        comparative_facts.append(
                            {
                                "concept": concept_name,
                                "label": label,
                                "value": cf_val,
                                "context_id": cf.contextID,
                                "fact_id": cf_fact_id,
                                "decimals": cf_decimals,
                                "unit": cf.unitID if (cf.unit is not None) else unit_id,
                                "period": cf_period,
                                "period_type": cf_period_type,
                                "start_date": str(cf_start)[:10] if cf_start else None,
                                "end_date": str(cf_end)[:10] if cf_end else None,
                            }
                        )
                else:
                    comp_dims = {}
                    dim_details = {}
                    for dq, dv in cf.context.qnameDims.items():
                        ax = str(dq)
                        ax_local = (
                            dq.localName
                            if hasattr(dq, "localName")
                            else ax.split(":")[-1]
                        )
                        if getattr(dv, "isExplicit", False) and getattr(
                            dv, "memberQname", None
                        ):
                            mq = dv.memberQname
                            mem = str(mq)
                            mem_local = (
                                mq.localName
                                if hasattr(mq, "localName")
                                else mem.split(":")[-1]
                            )
                            comp_dims[ax_local] = mem_local
                            dim_details[ax_local] = {
                                "type": "explicit_enhanced",
                                "axis_qname": ax,
                                "member_qname": mem,
                                "member_local_name": mem_local,
                                "axis_local_name": ax_local,
                                "source": "comparative_extraction",
                            }
                        elif (
                            getattr(dv, "isTyped", False)
                            and getattr(dv, "typedMember", None) is not None
                        ):
                            tval = str(
                                getattr(dv.typedMember, "stringValue", None)
                                or dv.typedMember
                            )
                            comp_dims[ax_local] = tval
                            dim_details[ax_local] = {
                                "type": "typed_enhanced",
                                "axis_qname": ax,
                                "typed_value": tval,
                                "axis_local_name": ax_local,
                                "source": "comparative_extraction",
                            }
                    comparative_dimensional_facts.append(
                        {
                            "concept": concept_name,
                            "concept_name": concept_name,
                            "label": label,
                            "value": cf_val,
                            "context_id": cf.contextID,
                            "fact_id": cf_fact_id,
                            "decimals": cf_decimals,
                            "unit": cf.unitID if (cf.unit is not None) else unit_id,
                            "unit_id": cf.unitID if (cf.unit is not None) else unit_id,
                            "period": cf_period,
                            "period_type": cf_period_type,
                            "start_date": str(cf_start)[:10] if cf_start else None,
                            "end_date": str(cf_end)[:10] if cf_end else None,
                            "dimensions": comp_dims,
                            "dimension_details": dim_details,
                            "has_dimensions": True,
                        }
                    )
        except Exception as comp_exc:
            logger.debug(
                f"Comparative fact extraction skipped for {concept_name}: {comp_exc}"
            )

        # Determine if concept should be treated as concrete
        is_effectively_concrete = False
        if concept_facts and any(f.xValue is not None for f in concept_facts):
            is_effectively_concrete = True
        elif all_dimensional_facts and any(
            f.get("value") is not None for f in all_dimensional_facts
        ):
            is_effectively_concrete = True

        # Extract calculation relationships
        calculations = self._extract_calculations(modelXbrl, concept)

        # Create line item with proper abstract checking
        abstract_value = (
            getattr(concept, "abstract", False) and not is_effectively_concrete
        )

        line_item = FinancialLineItem(
            concept_name=concept_name,
            label=label,
            value=value,
            context_id=context_id or "",
            unit_id=unit_id,
            period=period or "",
            level=level,
            order=order,
            abstract=abstract_value,
            preferred_label_role=preferred_label_role,
            fact_id=getattr(best_fact, "id", None) if best_fact is not None else None,
            dimensions=dimensions,
            all_dimensional_facts=all_dimensional_facts,
            comparative_facts=comparative_facts,
            comparative_dimensional_facts=comparative_dimensional_facts,
            calculations=calculations,
        )

        try:
            self._add_up_printed_members(
                line_item, concept, concept_facts, pres_rel_set
            )
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug("printed members of %s skipped: %s", concept_name, exc)

        # Process children
        child_rels = pres_rel_set.fromModelObject(concept)
        child_rels = sorted(child_rels, key=lambda r: getattr(r, "order", 0))

        for child_rel in child_rels:
            if hasattr(child_rel, "toModelObject"):
                child_concept = child_rel.toModelObject
                child_item = self._build_hierarchy_tree(
                    modelXbrl,
                    child_concept,
                    pres_rel_set,
                    level + 1,
                    visited.copy(),
                    arc=child_rel,
                )
                if child_item:
                    child_item.parent_concept = concept_name
                    line_item.children.append(child_item)

        return line_item

    def _extract_calculations(self, modelXbrl, concept):
        """Extract calculation relationships for a concept with proper null checking"""
        calculations = {
            "is_summation_parent": False,
            "summation_children": [],
            "is_summation_child": False,
            "summation_parents": [],
        }

        # Get calculation relationships
        calc_relationships = modelXbrl.relationshipSet(XbrlConst.summationItem)
        if not calc_relationships:
            return calculations

        # Check if this concept is a summation parent
        from_rels = calc_relationships.fromModelObject(concept)
        if from_rels:
            calculations["is_summation_parent"] = True
            for rel in from_rels:
                if hasattr(rel, "toModelObject") and rel.toModelObject is not None:
                    child_data = {
                        "concept": str(rel.toModelObject.qname),
                        "weight": getattr(rel, "weight", 1.0),
                        "order": getattr(rel, "order", None),
                        "label": rel.toModelObject.label()
                        if (
                            hasattr(rel.toModelObject, "label")
                            and rel.toModelObject.label()
                        )
                        else None,
                    }
                    calculations["summation_children"].append(child_data)

        # Check if this concept is a summation child
        to_rels = calc_relationships.toModelObject(concept)
        if to_rels:
            calculations["is_summation_child"] = True
            for rel in to_rels:
                if hasattr(rel, "fromModelObject") and rel.fromModelObject is not None:
                    parent_data = {
                        "concept": str(rel.fromModelObject.qname),
                        "weight": getattr(rel, "weight", 1.0),
                        "order": getattr(rel, "order", None),
                        "label": rel.fromModelObject.label()
                        if (
                            hasattr(rel.fromModelObject, "label")
                            and rel.fromModelObject.label()
                        )
                        else None,
                    }
                    calculations["summation_parents"].append(parent_data)

        return calculations

    def _calculate_statement_stats(
        self, hierarchy: List[FinancialLineItem]
    ) -> Dict[str, Any]:
        """Calculate enhanced statistics for a financial statement"""

        def count_items(items: List[FinancialLineItem], stats: Dict[str, int]):
            for item in items:
                stats["total_items"] += 1

                if item.value is not None:
                    stats["items_with_values"] += 1

                if item.abstract:
                    stats["abstract_items"] += 1
                else:
                    stats["concrete_items"] += 1

                if item.dimensions or item.all_dimensional_facts:
                    stats["items_with_dimensions"] += 1

                if item.all_dimensional_facts:
                    stats["dimensional_facts_count"] += len(item.all_dimensional_facts)
                    dimensional_values = [
                        f
                        for f in item.all_dimensional_facts
                        if f.get("value") is not None
                    ]
                    stats["dimensional_values_count"] += len(dimensional_values)

                if item.calculations.get("is_summation_parent", False):
                    stats["summation_parents"] += 1
                    stats["summation_children_total"] += len(
                        item.calculations.get("summation_children", [])
                    )

                if item.calculations.get("is_summation_child", False):
                    stats["summation_children"] += 1
                    stats["summation_parents_total"] += len(
                        item.calculations.get("summation_parents", [])
                    )

                stats["max_level"] = max(stats["max_level"], item.level)

                count_items(item.children, stats)

        stats = {
            "total_items": 0,
            "items_with_values": 0,
            "abstract_items": 0,
            "concrete_items": 0,
            "items_with_dimensions": 0,
            "dimensional_facts_count": 0,
            "dimensional_values_count": 0,
            "summation_parents": 0,
            "summation_children": 0,
            "summation_children_total": 0,
            "summation_parents_total": 0,
            "max_level": 0,
        }

        count_items(hierarchy, stats)

        result_stats: Dict[str, Any] = dict(stats)
        if stats["total_items"] > 0:
            result_stats["value_extraction_rate"] = round(
                (stats["items_with_values"] / stats["total_items"]) * 100, 1
            )
            result_stats["dimensional_coverage"] = round(
                (stats["items_with_dimensions"] / stats["total_items"]) * 100, 1
            )
        else:
            result_stats["value_extraction_rate"] = 0.0
            result_stats["dimensional_coverage"] = 0.0

        if stats["dimensional_facts_count"] > 0:
            result_stats["dimensional_value_rate"] = round(
                (stats["dimensional_values_count"] / stats["dimensional_facts_count"])
                * 100,
                1,
            )
        else:
            result_stats["dimensional_value_rate"] = 0.0

        if stats["total_items"] > 0:
            result_stats["calculation_parent_rate"] = round(
                (stats["summation_parents"] / stats["total_items"]) * 100, 1
            )
            result_stats["calculation_child_rate"] = round(
                (stats["summation_children"] / stats["total_items"]) * 100, 1
            )
        else:
            result_stats["calculation_parent_rate"] = 0.0
            result_stats["calculation_child_rate"] = 0.0

        return result_stats
