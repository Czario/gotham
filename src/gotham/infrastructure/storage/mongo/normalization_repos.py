"""
Database connection and repository classes.
"""

from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.database import Database
from bson import ObjectId
from typing import Optional, Dict, Any, Iterator
import logging
import re as _re

from gotham.domain.statements.models import (
    ConceptDocument,
    ValueDocument,
    FinancialStatement,
    Filing,
    Company,
)
from gotham.infrastructure.config.normalization import DatabaseConfig
from gotham.domain.concepts.row_identity import (
    dimension_signature as _dimension_signature,
)

logger = logging.getLogger(__name__)

_POLLUTED_PATH_SEGMENTS = ("404", "555")
_POLLUTED_PATH_RX = _re.compile(r"(^|\.)(404|555)(\.|$)")


def is_polluted_path(path: Any) -> bool:
    """True when path carries a page-number/pollution segment (404/555)."""
    if not path:
        return False
    return any(seg in _POLLUTED_PATH_SEGMENTS for seg in str(path).split("."))


class DatabaseConnection:
    """Manages MongoDB connections."""

    def __init__(self, config: DatabaseConfig):
        self.config = config
        self._source_client: Optional[MongoClient] = None
        self._target_client: Optional[MongoClient] = None
        self._source_db: Optional[Database] = None
        self._target_db: Optional[Database] = None

    @property
    def source_db(self) -> Database:
        """Get source database connection."""
        if self._source_db is None:
            if self._source_client is None:
                self._source_client = MongoClient(self.config.mongodb_uri)
            # Type checker doesn't understand we've verified _source_client is not None
            source_client = self._source_client
            assert source_client is not None
            self._source_db = source_client[self.config.source_db_name]
        return self._source_db

    @property
    def target_db(self) -> Database:
        """Get target database connection."""
        if self._target_db is None:
            if self._target_client is None:
                self._target_client = MongoClient(self.config.mongodb_uri)
            # Type checker doesn't understand we've verified _target_client is not None
            target_client = self._target_client
            assert target_client is not None
            self._target_db = target_client[self.config.database_name]
        return self._target_db

    def close(self):
        """Close database connections."""
        if self._source_client:
            self._source_client.close()
        if self._target_client:
            self._target_client.close()


class FinancialStatementRepository:
    """Repository for financial statements."""

    def __init__(self, db_connection: DatabaseConnection):
        self.db_connection = db_connection
        self._collection: Optional[Collection] = None

    @property
    def collection(self) -> Collection:
        """Get financial statements collection."""
        if self._collection is None:
            self._collection = self.db_connection.source_db["financial_statements"]
        return self._collection

    def find_all(self) -> Iterator[FinancialStatement]:
        """Find all financial statements."""
        cursor = self.collection.find({})
        for doc in cursor:
            yield FinancialStatement.from_dict(doc)


class FilingRepository:
    """Repository for filings."""

    def __init__(self, db_connection: DatabaseConnection):
        self.db_connection = db_connection
        self._collection: Optional[Collection] = None

    @property
    def collection(self) -> Collection:
        """Get filings collection."""
        if self._collection is None:
            self._collection = self.db_connection.source_db["filings"]
        return self._collection

    def find_by_id(self, filing_id: ObjectId) -> Optional[Filing]:
        """Find filing by ID."""
        doc = self.collection.find_one({"_id": filing_id})
        if doc:
            return Filing.from_dict(doc)
        return None


class ConceptRepository:
    """Repository for normalized concepts (includes both regular and dimensional concepts)."""

    def __init__(
        self,
        db_connection: DatabaseConnection,
        collection_name: str = "normalized_concepts",
    ):
        self.db_connection = db_connection
        self.collection_name = collection_name
        self._collection: Optional[Collection] = None

    @property
    def collection(self) -> Collection:
        """Get concepts collection."""
        if self._collection is None:
            self._collection = self.db_connection.target_db[self.collection_name]
        return self._collection

    def find_existing(
        self,
        company_cik: str,
        statement_type: str,
        concept: str,
        dimension_concept: bool = False,
        parent_concept: Optional[str] = None,
        label: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find existing concept (regular or dimensional).

        ``parent_concept`` scopes the lookup for ``custom:`` grouping headers:
        the SAME header name legitimately exists under several parents (e.g.
        ``custom:ProductSegmentation`` under Revenue AND Cost of Revenue), so
        matching on name alone collapses them into one row and orphans every
        parent but the last writer.
        Excludes 404/555 polluted paths.
        """
        logger.debug(
            f"Querying concept: company_cik={company_cik}, statement_type={statement_type}, concept={concept}, dimension_concept={dimension_concept}, parent_concept={parent_concept}"
        )
        # 1. Exact match on concept name
        query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "concept": concept,
            "dimension_concept": dimension_concept,
            "path": {"$not": _POLLUTED_PATH_RX},
        }
        if parent_concept is not None:
            query["parent_concept"] = parent_concept
        result = self.collection.find_one(query)
        if result:
            logger.debug(f"Found existing concept: {concept}")
            return result

        # 2. Match via aliases array (in-place updated or historically aliased tags)
        alias_query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "aliases": concept,
            "dimension_concept": dimension_concept,
            "path": {"$not": _POLLUTED_PATH_RX},
        }
        if parent_concept is not None:
            alias_query["parent_concept"] = parent_concept
        result = self.collection.find_one(alias_query)
        if result:
            logger.debug(f"Found existing concept via aliases: {concept}")
            return result

        # 3. Match via canonical equivalence class (for regular line items)
        if not dimension_concept and not str(concept).startswith("custom:"):
            from gotham.domain.concepts.canonical import equivalence_class

            eq_class = equivalence_class(concept)
            if len(eq_class) > 1:
                canon_query: Dict[str, Any] = {
                    "cik": company_cik,
                    "statement_type": statement_type,
                    "dimension_concept": False,
                    "path": {"$not": _POLLUTED_PATH_RX},
                    "$or": [
                        {"concept": {"$in": list(eq_class)}},
                        {"aliases": {"$in": list(eq_class)}},
                    ],
                }
                result = self.collection.find_one(canon_query)
                if result:
                    logger.debug(
                        f"Found existing concept via canonical equivalence: {concept} -> {result.get('concept')}"
                    )
                    return result

        # 4. Semantic label fallback under same statement (for placed line items)
        if label and not dimension_concept and not str(concept).startswith("custom:"):
            from gotham.domain.concepts.labels import clean_label as _clean_label

            target_lbl = _clean_label(label)
            if target_lbl:
                lbl_query: Dict[str, Any] = {
                    "cik": company_cik,
                    "statement_type": statement_type,
                    "dimension_concept": False,
                    "path": {"$not": _POLLUTED_PATH_RX},
                }
                if parent_concept is not None:
                    lbl_query["parent_concept"] = parent_concept
                for doc in self.collection.find(lbl_query):
                    if _clean_label(
                        doc.get("label")
                    ) == target_lbl and not is_polluted_path(doc.get("path")):
                        return doc

        logger.debug(
            f"Concept not found in DB: company_cik={company_cik}, statement_type={statement_type}, concept={concept}"
        )
        return None

    def find_concept_reference_for_hierarchy(
        self, statement_type: str, concept: str, dimension_concept: bool = False
    ) -> Optional[Dict[str, Any]]:
        """
        Find a reference concept from ANY company to copy path and order_key for hierarchy consistency.
        Uses the most common (majority) path and order_key when multiple references exist.

        Args:
            statement_type: Statement type to match
            concept: Concept name to find
            dimension_concept: Whether this is a dimensional concept

        Returns:
            Dict with most common path and order_key, or None if no references exist
        """
        logger.debug(
            f"Looking for reference concept for hierarchy: statement_type={statement_type}, concept={concept}, dimension_concept={dimension_concept}"
        )

        # Find all existing concepts (from any company) with this statement_type and concept name
        # that have both path and order_key defined
        cursor = self.collection.find(
            {
                "statement_type": statement_type,
                "concept": concept,
                "dimension_concept": dimension_concept,
                "path": {"$exists": True, "$ne": None},
                "order_key": {"$exists": True, "$ne": None},
            },
            {"path": 1, "order_key": 1, "cik": 1, "parent_concept": 1, "_id": 0},
        )

        # Collect all references
        references = list(cursor)

        if not references:
            logger.debug(
                f"No reference concept found for {concept} in {statement_type}"
            )
            return None

        if len(references) == 1:
            # Single reference - use it directly
            result = references[0]
            logger.debug(
                f"Found single reference from company {result.get('cik')}: path={result.get('path')}, order_key={result.get('order_key')}"
            )
            return result

        # Multiple references - find the most common path and order_key
        logger.debug(
            f"Found {len(references)} references for {concept}, selecting most common path and order_key"
        )

        # Count occurrences of each path
        from collections import Counter

        path_counts = Counter(ref["path"] for ref in references)
        order_key_counts = Counter(ref["order_key"] for ref in references)

        # Get the most common path and order_key
        most_common_path = path_counts.most_common(1)[0][0]
        most_common_order_key = order_key_counts.most_common(1)[0][0]

        # Find a reference company that has this combination (for logging purposes)
        reference_company = None
        for ref in references:
            if (
                ref["path"] == most_common_path
                and ref["order_key"] == most_common_order_key
            ):
                reference_company = ref["cik"]
                break

        # If no exact match, use first company with most common path
        if not reference_company:
            for ref in references:
                if ref["path"] == most_common_path:
                    reference_company = ref["cik"]
                    break

        result = {
            "path": most_common_path,
            "order_key": most_common_order_key,
            "cik": reference_company or references[0]["cik"],
            "parent_concept": None,
        }
        for ref in references:
            if (
                ref["path"] == most_common_path
                and ref["order_key"] == most_common_order_key
            ):
                result["parent_concept"] = ref.get("parent_concept")
                break
        if result["parent_concept"] is None and references:
            result["parent_concept"] = references[0].get("parent_concept")

        logger.info(
            f"Selected most common hierarchy for {concept}: path={most_common_path} ({path_counts[most_common_path]}/{len(references)} companies), order_key={most_common_order_key} ({order_key_counts[most_common_order_key]}/{len(references)} companies)"
        )

        return result

    def find_dimensional_existing(
        self,
        company_cik: str,
        statement_type: str,
        segment_type: str,
        concept: str,
        parent_concept_id: Optional[ObjectId] = None,
        context_id: Optional[str] = None,
        dimension_signature: Optional[str] = None,
        parent_header: Optional[str] = None,
        label: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find an existing dimensional concept.

        Identity is ``(cik, statement_type, parent concept, member, dimensional
        slice, parent_header)``.  ``context_id`` is deliberately NOT used: it is
        filing-specific, so including it created a new row for the same member
        on every filing (duplicate rows that then shared a path).
        Including ``parent_header`` ensures the same member routed through
        different custom grouping headers (e.g. custom:ProductSegmentation vs.
        bare) is treated as a distinct document.
        ``label`` provides fallback semantic matching when a company changes or
        refines its XBRL taxonomy tag for the same line item.
        """
        import re as _re

        query = {
            "cik": company_cik,
            "statement_type": statement_type,
            "$or": [
                {"concept": concept},
                {"aliases": concept},
                {"concept": {"$regex": f"_{_re.escape(concept)}$"}},
            ],
            "dimension_concept": True,
        }
        if parent_concept_id:
            query["concept_id"] = parent_concept_id
        if dimension_signature is not None:
            query["dimension_signature"] = dimension_signature
        # Scope by parent_header: None means bare (no grouping header). Mongo's
        # ``$in`` with None matches both explicit null and legacy missing fields.
        if parent_header:
            query["parent_header"] = parent_header
        else:
            query["parent_header"] = {"$in": [None, ""]}

        result = self.collection.find_one(query)
        if result:
            return result

        # Legacy fallback with dimension_signature missing: ONLY valid when the
        # incoming slice is a single-axis signature (never map a multi-axis sub-slice
        # onto a legacy 1-axis total row).
        if dimension_signature is not None and "|" not in dimension_signature:
            lq = {
                "cik": company_cik,
                "statement_type": statement_type,
                "$or": [
                    {"concept": concept},
                    {"aliases": concept},
                    {"concept": {"$regex": f"_{_re.escape(concept)}$"}},
                ],
                "dimension_concept": True,
                "dimension_signature": {"$exists": False},
            }
            if parent_concept_id:
                lq["concept_id"] = parent_concept_id
            if parent_header:
                lq["parent_header"] = parent_header
            else:
                lq["parent_header"] = {"$in": [None, ""]}
            res = self.collection.find_one(lq)
            if res:
                return res

        # Alias match under same parent + parent_header: when a member tag is in ``aliases``,
        # its ``dimension_signature`` embeds the old/new member QName and therefore differs
        # from the primary concept's ``dimension_signature``. Match by ``aliases`` without
        # requiring ``dimension_signature`` equality.
        alias_query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "aliases": concept,
            "dimension_concept": True,
        }
        if parent_concept_id:
            alias_query["concept_id"] = parent_concept_id
        if parent_header:
            alias_query["parent_header"] = parent_header
        else:
            alias_query["parent_header"] = {"$in": [None, ""]}
        alias_res = self.collection.find_one(alias_query)
        if alias_res:
            return alias_res

        # Semantic label fallback under same parent: if incoming concept tag changed
        # (e.g. meta:FamilyOfAppsMember -> us-gaap:AdvertisingMember), match the existing
        # placed row with the same cleaned label so it is updated in place.
        if label:
            from gotham.domain.concepts.labels import clean_label as _clean_label

            cleaned_target = _clean_label(label)
            if cleaned_target:
                label_query: Dict[str, Any] = {
                    "cik": company_cik,
                    "statement_type": statement_type,
                    "dimension_concept": True,
                    "path": {"$not": _POLLUTED_PATH_RX},
                }
                if parent_concept_id:
                    label_query["concept_id"] = parent_concept_id
                if parent_header:
                    label_query["parent_header"] = parent_header
                else:
                    label_query["parent_header"] = {"$in": [None, ""]}
                for doc in self.collection.find(label_query):
                    if _clean_label(
                        doc.get("label")
                    ) == cleaned_target and not is_polluted_path(doc.get("path")):
                        return doc

        return None

    def find_dimensional_candidates_by_parent_name(
        self,
        company_cik: str,
        statement_type: str,
        concept: str,
        parent_concept_name: str,
        dimension_signature: str,
        parent_header: Optional[str] = None,
        label: Optional[str] = None,
    ) -> list[Dict[str, Any]]:
        """Find same-slice dimensional rows whose parent ObjectId drifted.

        Old rows can retain a valid ``concept_name`` but point ``concept_id``
        at a parent row that was later promoted/deleted. In that case an
        ObjectId-only lookup misses the row and creates a duplicate member.
        This fallback is deliberately exact on the company, statement, member,
        semantic parent name, dimension signature, and grouping header.
        Legacy signatures are recomputed from the stored dimension payload.
        """
        import re as _re

        query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "$or": [
                {"concept": concept},
                {"aliases": concept},
                {"concept": {"$regex": f"_{_re.escape(concept)}$"}},
            ],
            "dimension_concept": True,
            "concept_name": parent_concept_name,
            "path": {"$not": _POLLUTED_PATH_RX},
        }
        if parent_header:
            query["parent_header"] = parent_header
        else:
            query["parent_header"] = {"$in": [None, ""]}

        candidates = [
            row
            for row in self.collection.find(query)
            if _dimension_signature(row.get("dimensions"), row.get("dimension_details"))
            == dimension_signature
            and not is_polluted_path(row.get("path"))
        ]
        if label and len(candidates) > 1:
            from gotham.domain.concepts.labels import clean_label as _clean_label

            target_lbl = _clean_label(label)
            if target_lbl:
                matching_lbl = [
                    r for r in candidates if _clean_label(r.get("label")) == target_lbl
                ]
                if matching_lbl:
                    return matching_lbl
        return candidates

    def find_by_id(self, concept_id: ObjectId) -> Optional[Dict[str, Any]]:
        """Find a concept by its _id."""
        return self.collection.find_one({"_id": concept_id})

    def find_by_concept_id(self, concept_id: ObjectId) -> Iterator[Dict[str, Any]]:
        """Find all dimensional concepts for a given concept_id."""
        cursor = self.collection.find(
            {"concept_id": concept_id, "dimension_concept": True}
        )
        for doc in cursor:
            yield doc

    def find_by_path(
        self,
        company_cik: str,
        statement_type: str,
        path: str,
        dimension_concept: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Find concept by path."""
        return self.collection.find_one(
            {
                "cik": company_cik,
                "statement_type": statement_type,
                "path": path,
                "dimension_concept": dimension_concept,
            }
        )

    def find_dimensional_by_path(
        self, concept_id: ObjectId, segment_type: str, path: str
    ) -> Optional[Dict[str, Any]]:
        """Find dimensional concept by path."""
        return self.collection.find_one(
            {
                "concept_id": concept_id,
                "segment_type": segment_type,
                "path": path,
                "dimension_concept": True,
            }
        )

    def find_children(
        self,
        company_cik: str,
        statement_type: str,
        parent_path: str,
        dimension_concept: bool = False,
    ) -> Iterator[Dict[str, Any]]:
        """Find child concepts by parent path."""
        # Find concepts whose path starts with parent_path followed by a dot
        pattern = f"^{parent_path}\\."
        cursor = self.collection.find(
            {
                "cik": company_cik,
                "statement_type": statement_type,
                "path": {"$regex": pattern},
                "dimension_concept": dimension_concept,
            }
        ).sort("order_key", 1)

        for doc in cursor:
            yield doc

    def find_dimensional_children(
        self, concept_id: ObjectId, segment_type: str, parent_path: str
    ) -> Iterator[Dict[str, Any]]:
        """Find child dimensional concepts by parent path."""
        # Find dimensional concepts whose path starts with parent_path followed by a dot
        pattern = f"^{parent_path}\\."
        cursor = self.collection.find(
            {
                "concept_id": concept_id,
                "segment_type": segment_type,
                "path": {"$regex": pattern},
                "dimension_concept": True,
            }
        ).sort("order_key", 1)

        for doc in cursor:
            yield doc

    def find_siblings(
        self,
        company_cik: str,
        statement_type: str,
        path: str,
        dimension_concept: bool = False,
    ) -> Iterator[Dict[str, Any]]:
        """Find sibling concepts at the same level."""
        # Extract parent path (everything before the last dot)
        if "." in path:
            parent_path = ".".join(path.split(".")[:-1])
            pattern = f"^{parent_path}\\.[^.]+$"  # Direct children only
        else:
            pattern = "^[^.]+$"  # Root level items only

        cursor = self.collection.find(
            {
                "cik": company_cik,
                "statement_type": statement_type,
                "path": {"$regex": pattern},
                "dimension_concept": dimension_concept,
            }
        ).sort("order_key", 1)

        for doc in cursor:
            yield doc

    def find_dimensional_siblings(
        self, concept_id: ObjectId, segment_type: str, path: str
    ) -> Iterator[Dict[str, Any]]:
        """Find sibling dimensional concepts at the same level."""
        # Extract parent path (everything before the last dot)
        if "." in path:
            parent_path = ".".join(path.split(".")[:-1])
            pattern = f"^{parent_path}\\.[^.]+$"  # Direct children only
        else:
            pattern = "^[^.]+$"  # Root level items only

        cursor = self.collection.find(
            {
                "concept_id": concept_id,
                "segment_type": segment_type,
                "path": {"$regex": pattern},
                "dimension_concept": True,
            }
        ).sort("order_key", 1)

        for doc in cursor:
            yield doc

    def insert(self, concept_doc: ConceptDocument) -> ObjectId:
        """Insert new concept document with duplicate prevention."""
        # Guard: abstract concepts are never inserted into the database
        # Exception: custom: abstract concepts (grouping headers created by the hierarchy agent) ARE allowed
        is_custom = concept_doc.concept.startswith("custom:")
        if (
            concept_doc.concept.split(":")[-1].endswith("Abstract")
            or getattr(concept_doc, "abstract", False)
        ) and not is_custom:
            raise ValueError(
                f"Refusing to insert abstract concept '{concept_doc.concept}' into database per business requirements"
            )

        # FIRST: Check if concept with same name already exists (most important check for sync behavior)
        # For dimensional concepts, use more specific matching
        if concept_doc.dimension_concept:
            # For dimensional concepts, check by segment_type, concept, parent concept_id, and context_id
            existing_concept = self.find_dimensional_existing(
                concept_doc.company_cik,
                concept_doc.statement_type,
                concept_doc.segment_type or "",
                concept_doc.concept,
                concept_doc.concept_id,  # parent concept_id
                concept_doc.context_id,
            )
        else:
            # For regular concepts, simple name-based matching.  Custom
            # grouping headers are additionally scoped by their parent.
            existing_concept = self.find_existing(
                concept_doc.company_cik,
                concept_doc.statement_type,
                concept_doc.concept,
                concept_doc.dimension_concept,
                parent_concept=(
                    concept_doc.parent_concept
                    if concept_doc.concept.startswith("custom:")
                    else None
                ),
            )

        if existing_concept:
            # Concept already exists - return existing ID instead of creating duplicate
            concept_type = (
                "Dimensional concept" if concept_doc.dimension_concept else "Concept"
            )
            logger.info(
                f"{concept_type} '{concept_doc.concept}' already exists with ID {existing_concept['_id']} - reusing existing (sync behavior)"
            )
            return existing_concept["_id"]

        # SECOND: Check for path-order duplicates before inserting
        if concept_doc.path and concept_doc.order_key:
            # Build duplicate check query
            duplicate_query = {
                "cik": concept_doc.company_cik,
                "statement_type": concept_doc.statement_type,
                "path": concept_doc.path,
                "order_key": concept_doc.order_key,
                "dimension_concept": concept_doc.dimension_concept,
            }

            # For dimensional concepts, also include segment_type in duplicate check
            if concept_doc.dimension_concept and hasattr(concept_doc, "segment_type"):
                duplicate_query["segment_type"] = concept_doc.segment_type

            existing_path_order = self.collection.find_one(duplicate_query)

            if (
                existing_path_order
                and existing_path_order.get("concept") != concept_doc.concept
            ):
                raise ValueError(
                    f"Duplicate path-order combination detected! "
                    f"Path: {concept_doc.path}, Order: {concept_doc.order_key}, "
                    f"Segment: {getattr(concept_doc, 'segment_type', 'N/A')}. "
                    f"Existing concept: {existing_path_order.get('concept')}, "
                    f"New concept: {concept_doc.concept}. "
                    f"Use DuplicatePreventionManager.safe_insert_concept() to auto-adjust order_key."
                )

        result = self.collection.insert_one(concept_doc.to_dict())
        concept_type = (
            "dimensional concept" if concept_doc.dimension_concept else "concept"
        )
        logger.debug(
            f"Inserted new {concept_type} '{concept_doc.concept}' with ID {result.inserted_id}"
        )
        return result.inserted_id


class ValueRepository:
    """Repository for concept values (includes both regular and dimensional values)."""

    def __init__(
        self, db_connection: DatabaseConnection, collection_name: str = "concept_values"
    ):
        self.db_connection = db_connection
        self.collection_name = collection_name
        self._collection: Optional[Collection] = None

    @property
    def collection(self) -> Collection:
        """Get values collection."""
        if self._collection is None:
            self._collection = self.db_connection.target_db[self.collection_name]
        return self._collection

    def find_existing_value(
        self,
        concept_id: ObjectId,
        reporting_period: Dict[str, Any],
        dimension_value: bool = False,
        dimensional_concept_id: Optional[ObjectId] = None,
        company_cik: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find existing value to prevent duplicates.

        FIX: previously matched the entire `reporting_period` subdocument
        (`"reporting_period": reporting_period`), which requires byte-for-byte
        equality on every field (accession_number, company_name, note, etc).
        Any drift in those metadata fields between calls made this match fail
        and always fall through to a fresh insert, silently creating duplicates.
        Now matches only on the true unique key: concept_id (+ company_cik) +
        fiscal_year + quarter — the same fields as the DB unique index.
        """
        query: Dict[str, Any] = {
            "concept_id": concept_id,
            "dimension_value": dimension_value,
        }
        if company_cik is not None:
            query["cik"] = company_cik
        if reporting_period.get("fiscal_year") is not None:
            query["reporting_period.fiscal_year"] = reporting_period["fiscal_year"]
        if reporting_period.get("quarter") is not None:
            query["reporting_period.quarter"] = reporting_period["quarter"]

        if dimension_value and dimensional_concept_id is not None:
            query["$or"] = [
                {"concept_id": dimensional_concept_id},
                {"dimensional_concept_id": dimensional_concept_id},
            ]

        doc = self.collection.find_one(query)
        if doc is None and not dimension_value:
            # Fallback: check without dimension_value constraint to match any
            # legacy document occupying this unique index slot (cik, concept_id, fy, q)
            fallback_query = dict(query)
            fallback_query.pop("dimension_value", None)
            doc = self.collection.find_one(fallback_query)
        return doc

    def find_dimensional_existing_value(
        self,
        dimensional_concept_id: ObjectId,
        reporting_period: Dict[str, Any],
        company_cik: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find existing dimensional value to prevent duplicates.

        Matches on fiscal_year + quarter (and company_cik if provided).
        Supports matching where the concept is stored in either dimensional_concept_id
        or concept_id, and with dimension_value True or False (to handle legacy/earnings rows).
        """
        query: Dict[str, Any] = {
            "$or": [
                {"dimensional_concept_id": dimensional_concept_id},
                {"concept_id": dimensional_concept_id},
            ],
        }
        if company_cik is not None:
            query["cik"] = company_cik
        if reporting_period.get("fiscal_year") is not None:
            query["reporting_period.fiscal_year"] = reporting_period["fiscal_year"]
        if reporting_period.get("quarter") is not None:
            query["reporting_period.quarter"] = reporting_period["quarter"]
        return self.collection.find_one(query)

    def find_by_concept_id(
        self, concept_id: ObjectId, dimension_value: bool = False
    ) -> Iterator[Dict[str, Any]]:
        """Find all values for a concept."""
        cursor = self.collection.find(
            {"concept_id": concept_id, "dimension_value": dimension_value}
        )
        for doc in cursor:
            yield doc

    def find_by_dimensional_concept_id(
        self, dimensional_concept_id: ObjectId
    ) -> Iterator[Dict[str, Any]]:
        """Find all values for a specific dimensional concept."""
        cursor = self.collection.find(
            {
                "$or": [
                    {"concept_id": dimensional_concept_id},
                    {"dimensional_concept_id": dimensional_concept_id},
                ],
                "dimension_value": True,
            }
        )
        for doc in cursor:
            yield doc

    def insert(self, value_doc: ValueDocument) -> ObjectId:
        """Insert new value document."""
        doc = value_doc.to_dict()
        doc.pop("_id", None)
        result = self.collection.insert_one(doc)
        return result.inserted_id


class CompanyRepository:
    """Repository for companies."""

    def __init__(self, db_connection: DatabaseConnection):
        self.db_connection = db_connection
        self._source_collection: Optional[Collection] = None
        self._target_collection: Optional[Collection] = None

    @property
    def source_collection(self) -> Collection:
        """Get source companies collection."""
        if self._source_collection is None:
            self._source_collection = self.db_connection.source_db["companies"]
        return self._source_collection

    @property
    def target_collection(self) -> Collection:
        """Get target companies collection."""
        if self._target_collection is None:
            self._target_collection = self.db_connection.target_db["companies"]
        return self._target_collection

    def find_all_source(self) -> Iterator[Company]:
        """Find all companies from source database."""
        cursor = self.source_collection.find({})
        for doc in cursor:
            yield Company.from_dict(doc)

    def insert_target(self, company: Company) -> ObjectId:
        """Insert company into target database."""
        result = self.target_collection.insert_one(company.to_dict())
        return result.inserted_id

    def count_target(self) -> int:
        """Count companies in target database."""
        return self.target_collection.count_documents({})

    def find_by_cik_target(self, cik: str) -> Optional[Company]:
        """Find company by CIK in target database."""
        doc = self.target_collection.find_one({"cik": cik})
        if doc:
            return Company.from_dict(doc)
        return None

    def find_by_ticker_source(self, ticker_symbol: str) -> Optional[Company]:
        """Find company by ticker symbol in source database."""
        doc = self.source_collection.find_one({"ticker_symbol": ticker_symbol.upper()})
        if doc:
            return Company.from_dict(doc)
        return None

    def find_by_ticker_target(self, ticker_symbol: str) -> Optional[Company]:
        """Find company by ticker symbol in target database."""
        doc = self.target_collection.find_one({"ticker_symbol": ticker_symbol.upper()})
        if doc:
            return Company.from_dict(doc)
        return None
