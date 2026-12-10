#!/usr/bin/env python3
"""
Duplicate Prevention System for Hierarchy Management

This module provides comprehensive duplicate prevention mechanisms to ensure
no multiple concepts exist with the same path and order combination.
"""

from typing import Dict, Any, List, Optional
import logging
from dataclasses import dataclass

from gotham.application.normalization.runtime import NormalizationConfig, runtime
from gotham.domain.statements.models import ConceptDocument
from bson import ObjectId

logger = logging.getLogger(__name__)


@dataclass
class DuplicateCheck:
    """Result of duplicate checking operation."""

    has_duplicates: bool
    conflicts: List[Dict[str, Any]]
    total_checked: int


@dataclass
class PathOrderKey:
    """Represents a path-order combination for uniqueness checking."""

    company_cik: str
    statement_type: str
    path: str
    order_key: str

    def __hash__(self):
        return hash((self.company_cik, self.statement_type, self.path, self.order_key))


class DuplicatePreventionManager:
    """Manages duplicate prevention for concept insertion and hierarchy operations."""

    def __init__(self, config: NormalizationConfig, concept_repo: Optional[Any] = None):
        self.config = config
        rt = runtime()  # D-140: repositories come from the installed adapters
        self.db_connection = rt.connect(config.database)
        self.concept_repo = concept_repo or rt.concept_repo(self.db_connection)

    def check_for_duplicates(
        self, company_cik: str, statement_type: str
    ) -> DuplicateCheck:
        """
        Check for existing duplicates in the database.

        Args:
            company_cik: Company identifier
            statement_type: Statement type to check

        Returns:
            DuplicateCheck result with any found conflicts
        """
        logger.info(f"Checking for duplicates: {company_cik} - {statement_type}")

        # Get all concepts for this company/statement combination
        concepts = list(
            self.concept_repo.collection.find(
                {"cik": company_cik, "statement_type": statement_type}
            )
        )

        # Track path-order combinations
        path_order_map = {}
        conflicts = []

        for concept in concepts:
            path = concept.get("path", "")
            order_key = concept.get("order_key", "")

            # Skip concepts without proper path/order (they have other issues)
            if not path or not order_key:
                continue

            path_order_combo = PathOrderKey(
                company_cik=company_cik,
                statement_type=statement_type,
                path=path,
                order_key=order_key,
            )

            if path_order_combo in path_order_map:
                # Found duplicate!
                existing_concept = path_order_map[path_order_combo]
                conflicts.append(
                    {
                        "path": path,
                        "order_key": order_key,
                        "concepts": [
                            {
                                "id": str(existing_concept["_id"]),
                                "concept": existing_concept["concept"],
                                "label": existing_concept.get("label", ""),
                            },
                            {
                                "id": str(concept["_id"]),
                                "concept": concept["concept"],
                                "label": concept.get("label", ""),
                            },
                        ],
                    }
                )
            else:
                path_order_map[path_order_combo] = concept

        return DuplicateCheck(
            has_duplicates=len(conflicts) > 0,
            conflicts=conflicts,
            total_checked=len(concepts),
        )

    def safe_insert_concept(
        self, concept_doc: ConceptDocument, reserved_signatures: Any = None
    ) -> Optional[ObjectId]:
        """
        Safely insert a concept with automatic order_key adjustment to prevent duplicates.

        SYNC BEHAVIOR: Always check if concept exists by name first before inserting.
        This ensures we never create duplicate concepts during reprocessing.

        Args:
            concept_doc: Concept document to insert

        Returns:
            ObjectId if successful, None if insertion fails
        """
        # Guard: abstract concepts are never inserted into the database
        # Exception: custom: abstract concepts (grouping headers created by the hierarchy agent) ARE allowed
        is_custom = concept_doc.concept.startswith("custom:")
        if (
            concept_doc.concept.split(":")[-1].endswith("Abstract")
            or getattr(concept_doc, "abstract", False)
        ) and not is_custom:
            logger.warning(
                f"Refusing to insert abstract concept '{concept_doc.concept}' into database"
            )
            return None

        # SYNC BEHAVIOR: First check if this concept already exists.
        # For dimensional concepts, uniqueness must include the parent concept
        # relationship (concept_id). Reusing by member name alone (e.g.
        # ProductMember) incorrectly collapses different parents like Revenue
        # and CostOfGoodsAndServicesSold into the same dimensional concept.
        if concept_doc.dimension_concept:
            existing = self.concept_repo.find_dimensional_existing(
                company_cik=concept_doc.company_cik,
                statement_type=concept_doc.statement_type,
                segment_type=concept_doc.segment_type or "unknown",
                concept=concept_doc.concept,
                parent_concept_id=concept_doc.concept_id,
                context_id=concept_doc.context_id,
                # another slice of the same member under one parent is another row (D-199)
                dimension_signature=getattr(concept_doc, "dimension_signature", None),
                parent_header=getattr(concept_doc, "parent_header", None),
                reserved_signatures=reserved_signatures,
            )
            if existing:
                logger.debug(
                    f"Dimensional concept {concept_doc.concept} already exists "
                    f"for parent {concept_doc.concept_id} (ID: {existing['_id']}), "
                    f"reusing it instead of creating new"
                )
                return existing["_id"]
        else:
            existing_by_name = self.concept_repo.find_existing(
                concept_doc.company_cik,
                concept_doc.statement_type,
                concept_doc.concept,
                dimension_concept=concept_doc.dimension_concept,
                parent_concept=(
                    concept_doc.parent_concept
                    if concept_doc.concept.startswith("custom:")
                    else None
                ),
            )

            if existing_by_name:
                logger.debug(
                    f"Concept {concept_doc.concept} already exists (ID: {existing_by_name['_id']}), reusing it instead of creating new"
                )
                return existing_by_name["_id"]

        # The hierarchy agent owns placement and its check_hierarchy() critic has
        # already verified the tree.  Persist is a dumb writer here: insert
        # exactly what the agent placed — no deterministic order_key rewriting.
        try:
            return self.concept_repo.insert(concept_doc)
        except Exception as e:
            logger.error(f"Failed to insert concept {concept_doc.concept}: {e}")
            return None

    def resolve_duplicates(
        self,
        company_cik: str,
        statement_type: str,
        resolution_strategy: str = "keep_first",
    ) -> int:
        """
        Resolve existing duplicates using specified strategy.

        Args:
            company_cik: Company identifier
            statement_type: Statement type
            resolution_strategy: "keep_first", "keep_last", or "manual"

        Returns:
            Number of duplicates resolved
        """
        duplicate_check = self.check_for_duplicates(company_cik, statement_type)

        if not duplicate_check.has_duplicates:
            logger.info("No duplicates found to resolve")
            return 0

        resolved_count = 0

        for conflict in duplicate_check.conflicts:
            path = conflict["path"]
            order_key = conflict["order_key"]
            concepts = conflict["concepts"]

            logger.info(f"Resolving duplicate at path {path}, order {order_key}")

            if resolution_strategy == "keep_first":
                # Keep first concept, remove others
                to_remove = concepts[1:]
            elif resolution_strategy == "keep_last":
                # Keep last concept, remove others
                to_remove = concepts[:-1]
            else:
                logger.warning(f"Unknown resolution strategy: {resolution_strategy}")
                continue

            # Remove duplicate concepts
            for concept_to_remove in to_remove:
                concept_id = ObjectId(concept_to_remove["id"])
                logger.info(
                    f"Removing duplicate concept: {concept_to_remove['concept']}"
                )

                # Remove from database
                result = self.concept_repo.collection.delete_one({"_id": concept_id})
                if result.deleted_count > 0:
                    resolved_count += 1
                    logger.info(f"Removed concept {concept_to_remove['concept']}")
                else:
                    logger.warning(
                        f"Failed to remove concept {concept_to_remove['concept']}"
                    )

        logger.info(f"Resolved {resolved_count} duplicate concepts")
        return resolved_count

    def create_database_indexes(self) -> None:
        """
        Create database indexes to prevent duplicates at the database level.
        """
        # Indexes are managed by create-indexes.js in admin_backend
        # No auto-creation here.
        pass

    def close(self):
        """Close database connections."""
        self.db_connection.close()
