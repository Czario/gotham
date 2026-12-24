"""
Database connection and repository classes.
"""

from pymongo import MongoClient

from gotham.infrastructure.storage.mongo.client import create_mongo_client
from pymongo.collection import Collection
from pymongo.database import Database
from bson import ObjectId
from typing import Optional, Dict, Any, Iterator
import logging
import re as _re

from gotham.domain.concepts.canonical import other_net_income_tags
from gotham.domain.concepts.line_survivors import (
    build_survivor_map,
    load_survivor_map,
    survivor,
)
from gotham.domain.concepts.placement import has_placement, place
from gotham.domain.concepts.row_identity import (
    POLLUTED_PATH_RX,
    POLLUTED_PATH_SEGMENTS,
    is_polluted_path,
    parent_path_of,
    part_of_slice,
    slice_key,
)
from gotham.domain.statements.models import (
    ConceptDocument,
    ValueDocument,
    Company,
)
from gotham.infrastructure.config.normalization import DatabaseConfig
from gotham.domain.concepts.row_identity import (
    dimension_signature as _dimension_signature,
)

logger = logging.getLogger(__name__)

# Polluted-path rules live in domain/concepts/row_identity.py (C11f, D-66).
_POLLUTED_PATH_SEGMENTS = POLLUTED_PATH_SEGMENTS
_POLLUTED_PATH_RX = POLLUTED_PATH_RX


class DatabaseConnection:
    """Manages MongoDB connections."""

    def __init__(self, config: DatabaseConfig):
        self.config = config
        self._target_client: Optional[MongoClient] = None
        self._target_db: Optional[Database] = None

    @property
    def target_db(self) -> Database:
        """Get target database connection."""
        if self._target_db is None:
            if self._target_client is None:
                self._target_client = create_mongo_client(self.config.mongodb_uri)
            # Type checker doesn't understand we've verified _target_client is not None
            target_client = self._target_client
            assert target_client is not None
            self._target_db = target_client[self.config.database_name]
        return self._target_db

    def close(self):
        """Close database connections."""
        if self._target_client:
            self._target_client.close()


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

    def _parent_paths_for_concept(
        self, company_cik: str, statement_type: str, parent_concept: str
    ) -> set[str]:
        """Resolve stored non-dimensional row path(s) matching ``parent_concept``."""
        or_clauses: list[Dict[str, Any]] = [{"concept": parent_concept}]
        db_ref = getattr(self.collection, "database", None)
        if db_ref is not None:
            try:
                raw_lids = [
                    str(lid)
                    for lid in db_ref["company_lines"].distinct(
                        "line_id",
                        {
                            "cik": company_cik,
                            "statement_type": statement_type,
                            "concepts": parent_concept,
                        },
                    )
                    if lid
                ]
                if raw_lids:
                    smap = load_survivor_map(db_ref, company_cik)
                    resolved = list(
                        dict.fromkeys(survivor(smap, lid) for lid in raw_lids)
                    )
                    if resolved:
                        or_clauses.append({"line_id": {"$in": resolved}})
            except Exception:
                pass
        query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "dimension_concept": {"$ne": True},
            "path": {"$not": _POLLUTED_PATH_RX},
            "$or": or_clauses,
        }
        paths: set[str] = set()
        for row in self.collection.find(query, {"path": 1}):
            path = str(row.get("path") or "").strip()
            if path and not is_polluted_path(path):
                paths.add(path)
        return paths

    def _find_one_under_parent(
        self, query: Dict[str, Any], parent_paths: Optional[set[str]]
    ) -> Optional[Dict[str, Any]]:
        """Find one row matching ``query``, scoped to direct children of ``parent_paths`` when given."""
        if parent_paths is None:
            return self.collection.find_one(query)
        if not parent_paths:
            return None
        for doc in self.collection.find(query):
            if parent_path_of(doc.get("path")) in parent_paths:
                return doc
        return None

    def find_existing(
        self,
        company_cik: str,
        statement_type: str,
        concept: str,
        dimension_concept: bool = False,
        parent_concept: Optional[str] = None,
        label: Optional[str] = None,
        label_parent: Optional[str] = None,
        reserved_concepts: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find existing concept (regular or dimensional).

        The label fallback is the last resort and never returns a row that is
        another line of the same filing (``reserved_concepts``) or that hangs
        under another parent line than the incoming row (``label_parent``): an
        accrued "Inventory" liability is not the "Inventory" asset (D-208).

        ``parent_concept`` scopes the lookup for ``custom:`` grouping headers by
        matching children whose ``path`` sits directly under the stored parent
        row's ``path``: the SAME header name legitimately exists under several
        parents (e.g. ``custom:ProductSegmentation`` under Revenue AND Cost of
        Revenue), so matching on name alone collapses them into one row.
        Excludes 404/555 polluted paths.
        """
        logger.debug(
            f"Querying concept: company_cik={company_cik}, statement_type={statement_type}, concept={concept}, dimension_concept={dimension_concept}, parent_concept={parent_concept}"
        )
        parent_paths: Optional[set[str]] = (
            self._parent_paths_for_concept(company_cik, statement_type, parent_concept)
            if parent_concept is not None
            else None
        )
        # 1. Exact match on concept name
        query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "concept": concept,
            "dimension_concept": dimension_concept,
            "path": {"$not": _POLLUTED_PATH_RX},
        }
        result = self._find_one_under_parent(query, parent_paths)
        if result:
            logger.debug(f"Found existing concept: {concept}")
            return result

        # 2. Match via historical concepts recorded on company_lines
        db_ref = getattr(self.collection, "database", None)
        smap: dict[str, str] = {}
        line_ids_with_tag: list[str] = []
        resolved_ids: list[str] = []
        if db_ref is not None:
            try:
                line_ids_with_tag = [
                    str(lid)
                    for lid in db_ref["company_lines"].distinct(
                        "line_id",
                        {
                            "cik": company_cik,
                            "statement_type": statement_type,
                            "concepts": concept,
                        },
                    )
                    if lid
                ]
                if line_ids_with_tag:
                    smap = load_survivor_map(db_ref, company_cik)
                    resolved_ids = list(
                        dict.fromkeys(survivor(smap, lid) for lid in line_ids_with_tag)
                    )
            except Exception:
                line_ids_with_tag = []
                resolved_ids = []
        result = None
        # D-184: never route onto a distinct net income measure
        other_net_income = other_net_income_tags(concept)
        if resolved_ids:
            alias_query: Dict[str, Any] = {
                "cik": company_cik,
                "statement_type": statement_type,
                "line_id": {"$in": resolved_ids},
                "dimension_concept": dimension_concept,
                "path": {"$not": _POLLUTED_PATH_RX},
            }
            if other_net_income:
                alias_query["concept"] = {"$nin": other_net_income}
            result = self._find_one_under_parent(alias_query, parent_paths)
        reserved_here = {str(c) for c in (reserved_concepts or ()) if c} - {
            str(concept)
        }
        if result and str(result.get("concept") or "") in reserved_here:
            # the filing reports both tags as lines of their own: drop the tag from company_lines (D-208)
            if db_ref is not None and line_ids_with_tag:
                pull_ids = list(dict.fromkeys([*line_ids_with_tag, *resolved_ids]))
                db_ref["company_lines"].update_many(
                    {"line_id": {"$in": pull_ids}},
                    {"$pull": {"concepts": concept}},
                )
            logger.warning(
                "Dropped historical concept %s from %s: both are lines of the same filing",
                concept,
                result.get("concept"),
            )
            result = None
        if result:
            logger.debug(f"Found existing concept via company_lines: {concept}")
            return result

        # 2b. Same tag under another namespace prefix or spelled with different
        # capitalisation (a company renames its prefix, or restates its own tag as a
        # standard one): the local name is the same line item (D-191)
        if not dimension_concept and not str(concept).startswith("custom:"):
            local = str(concept).rpartition(":")[2]
            if local:
                ns_query: Dict[str, Any] = {
                    "cik": company_cik,
                    "statement_type": statement_type,
                    "dimension_concept": False,
                    "path": {"$not": _POLLUTED_PATH_RX},
                    "concept": {
                        "$regex": f"^[^:]+:{_re.escape(local)}$",
                        "$options": "i",
                    },
                }
                result = self._find_one_under_parent(ns_query, parent_paths)
                if result:
                    logger.debug(
                        f"Found existing concept via local name: {concept} -> {result.get('concept')}"
                    )
                    return result

        # 3. Match via canonical equivalence class (for regular line items)
        if not dimension_concept and not str(concept).startswith("custom:"):
            from gotham.domain.concepts.canonical import equivalence_class

            eq_class = equivalence_class(concept)
            if len(eq_class) > 1:
                eq_lids: list[str] = []
                if db_ref is not None:
                    try:
                        raw_eq_lids = [
                            str(lid)
                            for lid in db_ref["company_lines"].distinct(
                                "line_id",
                                {
                                    "cik": company_cik,
                                    "statement_type": statement_type,
                                    "concepts": {"$in": list(eq_class)},
                                },
                            )
                            if lid
                        ]
                        if raw_eq_lids:
                            if not smap:
                                smap = load_survivor_map(db_ref, company_cik)
                            eq_lids = list(
                                dict.fromkeys(
                                    survivor(smap, lid) for lid in raw_eq_lids
                                )
                            )
                    except Exception:
                        eq_lids = []
                eq_or: list[Dict[str, Any]] = [{"concept": {"$in": list(eq_class)}}]
                if eq_lids:
                    eq_or.append({"line_id": {"$in": eq_lids}})
                canon_query: Dict[str, Any] = {
                    "cik": company_cik,
                    "statement_type": statement_type,
                    "dimension_concept": False,
                    "path": {"$not": _POLLUTED_PATH_RX},
                    "$or": eq_or,
                }
                if other_net_income:
                    canon_query["concept"] = {"$nin": other_net_income}
                if reserved_here:
                    canon_query["concept"] = {
                        **(canon_query.get("concept") or {}),
                        "$nin": sorted(
                            set((canon_query.get("concept") or {}).get("$nin", []))
                            | reserved_here
                        ),
                    }
                result = self.collection.find_one(canon_query)
                if result:
                    logger.debug(
                        f"Found existing concept via canonical equivalence: {concept} -> {result.get('concept')}"
                    )
                    return result

        # 4. Semantic label fallback under same statement (for placed line items)
        if label and not dimension_concept and not str(concept).startswith("custom:"):
            from gotham.domain.concepts.canonical import are_distinct_net_income
            from gotham.domain.concepts.labels import CATCH_ALL_LABELS
            from gotham.domain.concepts.labels import clean_label as _clean_label

            target_lbl = _clean_label(label)
            if target_lbl and target_lbl.lower() not in CATCH_ALL_LABELS:
                lbl_query: Dict[str, Any] = {
                    "cik": company_cik,
                    "statement_type": statement_type,
                    "dimension_concept": False,
                    "path": {"$not": _POLLUTED_PATH_RX},
                }
                reserved = {str(c) for c in (reserved_concepts or ()) if c} - {
                    str(concept)
                }
                want_parent = str(label_parent or "").rpartition(":")[2]
                line_concepts: Dict[str, list[str]] = {}
                if db_ref is not None and reserved:
                    try:
                        cl_docs = list(
                            db_ref["company_lines"].find(
                                {"cik": company_cik, "statement_type": statement_type},
                                {"line_id": 1, "concepts": 1, "merged_into": 1},
                            )
                        )
                        cl_smap = build_survivor_map(cl_docs)
                        for cl in cl_docs:
                            if cl.get("line_id"):
                                lid_str = str(cl["line_id"])
                                tags = [str(c) for c in (cl.get("concepts") or []) if c]
                                line_concepts[lid_str] = list(
                                    dict.fromkeys(
                                        [*line_concepts.get(lid_str, []), *tags]
                                    )
                                )
                                surv = survivor(cl_smap, lid_str)
                                if surv != lid_str and tags:
                                    line_concepts[surv] = list(
                                        dict.fromkeys(
                                            [*line_concepts.get(surv, []), *tags]
                                        )
                                    )
                    except Exception:
                        line_concepts = {}
                lbl_docs = list(self.collection.find(lbl_query))
                concept_by_path = {
                    str(d["path"]): str(d.get("concept") or "")
                    for d in lbl_docs
                    if d.get("path")
                }
                for doc in lbl_docs:
                    if (
                        parent_paths is not None
                        and parent_path_of(doc.get("path")) not in parent_paths
                    ):
                        continue
                    if _clean_label(
                        doc.get("label")
                    ) == target_lbl and not is_polluted_path(doc.get("path")):
                        from gotham.domain.concepts.line_match import (
                            are_incompatible_concepts,
                        )

                        if are_distinct_net_income(
                            concept, doc.get("concept") or ""
                        ) or are_incompatible_concepts(
                            concept,
                            str(doc.get("concept") or ""),
                            label,
                            doc.get("label"),
                        ):
                            continue
                        doc_tags = {str(doc.get("concept") or "")}
                        if doc.get("line_id"):
                            doc_tags.update(line_concepts.get(str(doc["line_id"]), ()))
                        if reserved & doc_tags:
                            continue
                        p_path = parent_path_of(doc.get("path"))
                        has_parent = (
                            concept_by_path.get(p_path, "").rpartition(":")[2]
                            if p_path
                            else ""
                        )
                        if want_parent and has_parent and want_parent != has_parent:
                            continue
                        return doc

        logger.debug(
            f"Concept not found in DB: company_cik={company_cik}, statement_type={statement_type}, concept={concept}"
        )
        return None

    def _dim_line_ids(
        self, company_cik: str, statement_type: str, concept: str
    ) -> list[str]:
        """Surviving ``line_id``s of dimensional lines in ``company_lines`` that ever used ``concept``."""
        db_ref = getattr(self.collection, "database", None)
        if db_ref is None:
            return []
        try:
            raw = [
                str(lid)
                for lid in db_ref["company_lines"].distinct(
                    "line_id",
                    {
                        "cik": company_cik,
                        "statement_type": statement_type,
                        "dimension": True,
                        "concepts": concept,
                    },
                )
                if lid
            ]
            if not raw:
                return []
            smap = load_survivor_map(db_ref, company_cik)
            return list(dict.fromkeys(survivor(smap, lid) for lid in raw))
        except Exception:
            return []

    def _line_or(
        self, company_cik: str, statement_type: str, concept: str
    ) -> list[Dict[str, Any]]:
        lids = self._dim_line_ids(company_cik, statement_type, concept)
        if not lids:
            return []
        return [{"line_id": {"$in": lids}}]

    def _parent_path_regex(
        self, parent_concept_id: Optional[ObjectId]
    ) -> Optional[Dict[str, Any]]:
        """Build a MongoDB ``path`` prefix filter for descendants of ``parent_concept_id``."""
        if not parent_concept_id:
            return None
        parent_doc = self.find_by_id(parent_concept_id)
        parent_path = str((parent_doc or {}).get("path") or "").strip()
        if not parent_path or is_polluted_path(parent_path):
            return None
        return {"$regex": f"^{_re.escape(parent_path)}\\."}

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
        reserved_signatures: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find an existing dimensional concept.

        ``reserved_signatures`` are slices the same filing reports on their own: the
        alias and label fallbacks (renamed members) never return their rows (D-199).

        Identity is ``(cik, statement_type, parent path prefix, member, dimensional
        slice, parent_header)``.  ``context_id`` is deliberately NOT used: it is
        filing-specific, so including it created a new row for the same member
        on every filing (duplicate rows that then shared a path).
        Including ``parent_header`` ensures the same member routed through
        different custom grouping headers (e.g. custom:ProductSegmentation vs.
        bare) is treated as a distinct document.
        ``label`` provides fallback semantic matching when a company changes or
        refines its XBRL taxonomy tag for the same line item.
        """

        parent_path_filter = self._parent_path_regex(parent_concept_id)
        dim_lids = self._dim_line_ids(company_cik, statement_type, concept)
        dim_or: list[Dict[str, Any]] = [
            {"concept": concept},
            {"concept": {"$regex": f"_{_re.escape(concept)}$"}},
        ]
        if dim_lids:
            dim_or.append({"line_id": {"$in": dim_lids}})

        query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "$or": dim_or,
            "dimension_concept": True,
        }
        if parent_path_filter is not None:
            query["path"] = parent_path_filter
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
            lq: Dict[str, Any] = {
                "cik": company_cik,
                "statement_type": statement_type,
                "$or": dim_or,
                "dimension_concept": True,
                "dimension_signature": {"$exists": False},
            }
            if parent_path_filter is not None:
                lq["path"] = parent_path_filter
            if parent_header:
                lq["parent_header"] = parent_header
            else:
                lq["parent_header"] = {"$in": [None, ""]}
            res = self.collection.find_one(lq)
            if res:
                return res

        # D-214: the same slice stored with a grouping header while this filing gives
        # none (or the reverse). A missing header is missing information, not another
        # grouping, so a single stored row of the same parent, member and slice is
        # the row. Two such rows (the member really sits under two headers) stay apart.
        if dimension_signature is not None:
            other_header: Dict[str, Any] = (
                {"$in": [None, ""]} if parent_header else {"$nin": [None, ""]}
            )
            hdr_or: list[Dict[str, Any]] = [{"concept": concept}]
            if dim_lids:
                hdr_or.append({"line_id": {"$in": dim_lids}})
            header_query: Dict[str, Any] = {
                "cik": company_cik,
                "statement_type": statement_type,
                "$or": hdr_or,
                "dimension_concept": True,
                "dimension_signature": dimension_signature,
                "parent_header": other_header,
                "path": parent_path_filter or {"$not": _POLLUTED_PATH_RX},
            }
            try:
                same_slice = list(self.collection.find(header_query))
            except (AttributeError, TypeError):  # a store that cannot list rows
                same_slice = []
            if len(same_slice) == 1 and not is_polluted_path(same_slice[0].get("path")):
                return same_slice[0]

        # D-217: the same slice written when the filer used another prefix of its own
        # (``old:StoresMember``, after a change of name ``new:StoresMember``), on any
        # number of axes. Scoped like the exact lookup, then like D-214.
        if dimension_signature and parent_path_filter is not None:
            own_key = slice_key(dimension_signature)
            prefix_query: Dict[str, Any] = {
                "cik": company_cik,
                "statement_type": statement_type,
                "dimension_concept": True,
                "path": parent_path_filter,
            }
            try:
                renamed = [
                    doc
                    for doc in self.collection.find(prefix_query)
                    if doc.get("dimension_signature") != dimension_signature
                    and slice_key(doc.get("dimension_signature")) == own_key
                    and str(doc.get("dimension_signature"))
                    not in set(reserved_signatures or ())
                    and not is_polluted_path(doc.get("path"))
                ]
            except (AttributeError, TypeError):  # a store that cannot list rows
                renamed = []
            under_header = [
                doc
                for doc in renamed
                if (doc.get("parent_header") or None) == (parent_header or None)
            ]
            headerless = [
                doc
                for doc in renamed
                if bool(doc.get("parent_header")) != bool(parent_header)
            ]
            for found in (under_header, headerless):
                if len(found) == 1:
                    return found[0]

        # D-212: the same member under the same parent, tagged on another axis
        # (a filer moves "Government" from the segment axis to a customer-type
        # axis). The member name decides before any label does. A slice this
        # filing also reports on its own stays a row of its own (D-199).
        if dimension_signature is not None and "|" not in dimension_signature:
            reserved_now = set(reserved_signatures or ())
            member_query: Dict[str, Any] = {
                "cik": company_cik,
                "statement_type": statement_type,
                "$or": [
                    {"concept": concept},
                    *self._line_or(company_cik, statement_type, concept),
                ],
                "dimension_concept": True,
                "path": parent_path_filter or {"$not": _POLLUTED_PATH_RX},
            }
            if parent_header:
                member_query["parent_header"] = parent_header
            else:
                member_query["parent_header"] = {"$in": [None, ""]}
            try:
                same_member_rows = sorted(
                    self.collection.find(member_query), key=lambda d: str(d["_id"])
                )
            except (AttributeError, TypeError):  # a store that cannot list rows
                same_member_rows = []
            for doc in same_member_rows:
                own = str(doc.get("dimension_signature") or "")
                if "|" in own or own in reserved_now:
                    continue
                if is_polluted_path(doc.get("path")):
                    continue
                return doc

        # Alias match under same parent + parent_header: when a member tag is in ``aliases``,
        # its ``dimension_signature`` embeds the old/new member QName and therefore differs
        # from the primary concept's ``dimension_signature``. Match by ``aliases`` without
        # requiring ``dimension_signature`` equality.
        alias_query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "dimension_concept": True,
        }
        alias_or = self._line_or(company_cik, statement_type, concept)
        alias_query["$or"] = alias_or or [{"line_id": {"$in": []}}]
        if parent_path_filter is not None:
            alias_query["path"] = parent_path_filter
        if parent_header:
            alias_query["parent_header"] = parent_header
        else:
            alias_query["parent_header"] = {"$in": [None, ""]}
        reserved = set(reserved_signatures or ())
        alias_res = self.collection.find_one(alias_query)
        if alias_res and part_of_slice(
            alias_res.get("dimension_signature"), dimension_signature
        ):  # D-286: another row of the tag may still be the line renamed
            alias_res = next(
                (
                    doc
                    for doc in self.collection.find(alias_query)
                    if not part_of_slice(
                        doc.get("dimension_signature"), dimension_signature
                    )
                ),
                None,
            )
        if (
            alias_res
            and str(alias_res.get("dimension_signature") or "") not in reserved
        ):
            return alias_res

        # Semantic label fallback under same parent: if incoming concept tag changed
        # (e.g. a company member tag -> us-gaap:AdvertisingMember), match the existing
        # placed row with the same cleaned label so it is updated in place.
        if label:
            from gotham.domain.concepts.labels import clean_label as _clean_label

            cleaned_target = _clean_label(label)
            if cleaned_target:
                label_query: Dict[str, Any] = {
                    "cik": company_cik,
                    "statement_type": statement_type,
                    "dimension_concept": True,
                    "path": parent_path_filter or {"$not": _POLLUTED_PATH_RX},
                }
                if parent_header:
                    label_query["parent_header"] = parent_header
                else:
                    label_query["parent_header"] = {"$in": [None, ""]}
                for doc in self.collection.find(label_query):
                    if _clean_label(
                        doc.get("label")
                    ) == cleaned_target and not is_polluted_path(doc.get("path")):
                        own = doc.get("dimension_signature")
                        if str(own or "") in reserved or part_of_slice(
                            own, dimension_signature
                        ):
                            continue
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

        query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "$or": [
                {"concept": concept},
                *self._line_or(company_cik, statement_type, concept),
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
        """Find all dimensional concepts under a parent concept's path."""
        parent_doc = self.find_by_id(concept_id)
        parent_path = str((parent_doc or {}).get("path") or "").strip()
        if not parent_path or is_polluted_path(parent_path):
            return
        query: Dict[str, Any] = {
            "dimension_concept": True,
            "path": {"$regex": f"^{_re.escape(parent_path)}\\."},
        }
        if parent_doc and parent_doc.get("cik"):
            query["cik"] = parent_doc["cik"]
        if parent_doc and parent_doc.get("statement_type"):
            query["statement_type"] = parent_doc["statement_type"]
        for doc in self.collection.find(query):
            if not is_polluted_path(doc.get("path")):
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
                # another slice of the same member under one parent is another row (D-199)
                dimension_signature=getattr(concept_doc, "dimension_signature", None),
                parent_header=getattr(concept_doc, "parent_header", None),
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
        return self.insert_new(concept_doc)

    def insert_new(self, concept_doc: ConceptDocument) -> ObjectId:
        """Insert a row the caller knows to be new, without looking for it by name.

        Every row is inserted with a usable (path, order_key) of its own; one the
        agent did not give, or gave twice, gets a default slot."""
        doc = concept_doc.to_dict()
        for _retired in (
            "parent_path",
            "parent_concept",
            "parent_concept_id",
            "concept_id",
        ):
            doc.pop(_retired, None)
        taken = None
        if has_placement(concept_doc.path, concept_doc.order_key):
            duplicate_query = {
                "cik": concept_doc.company_cik,
                "statement_type": concept_doc.statement_type,
                "path": concept_doc.path,
                "order_key": concept_doc.order_key,
                "dimension_concept": concept_doc.dimension_concept,
            }
            if concept_doc.dimension_concept and hasattr(concept_doc, "segment_type"):
                duplicate_query["segment_type"] = concept_doc.segment_type
            taken = self.collection.find_one(duplicate_query)
        if taken or not has_placement(concept_doc.path, concept_doc.order_key):
            place(
                doc,
                self.collection.find(
                    {
                        "cik": concept_doc.company_cik,
                        "statement_type": concept_doc.statement_type,
                    }
                ),
                parent_concept=concept_doc.parent_concept,
                parent_path=concept_doc.parent_path,
                parent_concept_id=concept_doc.parent_concept_id
                or (concept_doc.concept_id if concept_doc.dimension_concept else None),
            )
            concept_doc.path, concept_doc.order_key = doc["path"], doc["order_key"]
            logger.warning(
                "Default placement %s/%s for %s %s %s",
                doc["path"],
                doc["order_key"],
                concept_doc.company_cik,
                concept_doc.statement_type,
                concept_doc.concept,
            )

        result = self.collection.insert_one(doc)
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
        self._target_collection: Optional[Collection] = None

    @property
    def target_collection(self) -> Collection:
        """Get target companies collection."""
        if self._target_collection is None:
            self._target_collection = self.db_connection.target_db["companies"]
        return self._target_collection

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
