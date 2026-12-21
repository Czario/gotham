"""``FinancialNormalizationService``: dimensional concept rows: processing, lookup, coalescing and creation (D-144).

Methods moved verbatim from ``service.py``; the service class there combines
this mixin with the others.
"""

import re
from typing import Any, Dict, Optional

from bson import ObjectId

from gotham.application.normalization.duplicate_prevention import (
    DuplicatePreventionManager,
)
from gotham.application.normalization.member_match import pick_same_member
from gotham.application.normalization.row_naming import (
    apply_names,
    incoming_is_newer,
    line_concepts_map,
    matching_line_ids,
    name_updates,
    record_row_concepts,
    row_extra_concepts,
    row_is_newer,
)
from gotham.application.normalization.runtime import runtime
from gotham.application.normalization.service_base import (
    ServiceMixinBase,
    logger,
)
from gotham.domain.concepts.dimension_axes import (
    member_stem,
    same_member,
)
from gotham.domain.concepts.labels import clean_label
from gotham.domain.concepts.primary_name import period_end
from gotham.domain.concepts.row_identity import (
    dimension_signature as _dim_sig,
    slice_key,
)
from gotham.domain.concepts.row_identity import (
    is_polluted_path,
    row_key_str,
)
from gotham.domain.statements.models import (
    ConceptDocument,
    ConceptKey,
)


_AGGREGATE_STEMS = frozenset(
    {"operatingsegments", "reportablesegments", "allsegments", "eliminations", "total"}
)


def _primary_axis_details(concept: str, dimension_details: Any) -> dict:
    """The ``dimension_details`` entry of the row's own member.

    A multi-axis fact (consolidation items + business segments) names its row by
    the meaningful member, so the label comes from that axis, not the first one.
    """
    if not isinstance(dimension_details, dict):
        return {}
    targets = [concept]
    if "_" in concept:
        targets.append(concept.split("_")[-1])
    for target in targets:
        for details in dimension_details.values():
            if isinstance(details, dict) and details.get("member_qname") == target:
                return details
    for details in dimension_details.values():
        if isinstance(details, dict) and "member_qname" in details:
            return details
    return {}


def _member_row_label(concept: str, dimension_data: dict) -> Optional[str]:
    """The label a breakdown row is stored with: its member's label first."""
    details = _primary_axis_details(concept, dimension_data.get("dimension_details"))
    return (
        details.get("member_label")
        or details.get("member_local_name")
        or dimension_data.get("fact_label")
        or dimension_data.get("label")
    )


class DimensionalMixin(ServiceMixinBase):
    """Mixin of ``FinancialNormalizationService``: dimensional concept rows: processing, lookup, coalescing and creation."""

    def _process_dimensional_data_enhanced(
        self,
        concept_id: ObjectId,
        statement,
        filing,
        item: dict,
        dimensional_concept_mapping: Dict[tuple, ObjectId],
        replace_existing: bool = False,
        allow_new_concepts: bool = True,
        concept_mapping: Optional[Dict[str, ObjectId]] = None,
        only_if_revised: bool = False,
    ) -> None:
        """Process dimensional values using pre-created dimensional concepts."""
        if "dimensional_facts" not in item:
            return

        dimensional_facts = item["dimensional_facts"]
        if not isinstance(dimensional_facts, list):
            logger.warning(
                f"Dimensional facts is not a list for concept {item['concept']}"
            )
            return

        logger.debug(
            f"Processing dimensional values for {len(dimensional_facts)} dimensional concepts for concept {item['concept']}"
        )

        processed_dimensional_count = 0
        processed_metadata_count = 0

        for dimension_data in dimensional_facts:
            if not isinstance(dimension_data, dict):
                logger.debug(f"Skipping non-dict dimensional data: {dimension_data}")
                continue

            # Check if this is a metadata-only dimensional fact (like {"decimals": "-6"})
            has_dimensions = bool(
                dimension_data.get("dimensions")
                or dimension_data.get("dimension_details")
            )
            has_value = "value" in dimension_data

            if not has_dimensions and not has_value:
                # This is a metadata-only fact (like {"decimals": "-6"})
                # This metadata will be preserved with the parent concept via _extract_metadata_from_dimensional_facts
                metadata_fields = {
                    k: v
                    for k, v in dimension_data.items()
                    if k not in ["dimensions", "dimension_details", "value"]
                }
                if metadata_fields:
                    logger.debug(
                        f"Found metadata-only dimensional fact for {item['concept']} (will be preserved with parent): {metadata_fields}"
                    )
                    processed_metadata_count += 1
                continue

            # Process dimensional facts that have dimensions (with or without values)
            try:
                # Determine segment info to find the pre-created dimensional concept
                segment_type, concept = self._determine_segment_info(dimension_data)

                # Skip if we couldn't determine meaningful segment info
                if segment_type == "unknown" and concept == "unknown":
                    logger.debug(
                        f"Skipping dimensional fact with unknown segment info: {dimension_data}"
                    )
                    continue

                true_parent = dimension_data.get("concept_name", item["concept"])
                dimensional_concept_id = dimensional_concept_mapping.get(
                    (item["concept"], concept)
                ) or dimensional_concept_mapping.get((true_parent, concept))
                # The mapping is keyed by parent and lead member. A fact on another slice
                # of the same lead member belongs to its own row (D-199).
                _other_slice = bool(
                    dimensional_concept_id
                    and not self._row_has_slice(
                        dimensional_concept_id, dimension_data, filing.form_type
                    )
                )
                if _other_slice:
                    dimensional_concept_id = None

                # Dynamic fallback: ensure all segmentation data across all companies is captured
                if not dimensional_concept_id and (allow_new_concepts or _other_slice):
                    cmap = concept_mapping or {}
                    parent_id = (
                        cmap.get(true_parent) or cmap.get(item["concept"]) or concept_id
                    )
                    if parent_id:
                        try:
                            dimensional_concept_id = (
                                self._get_or_create_dimensional_concept(
                                    concept_id=parent_id,
                                    company_cik=statement.company_cik,
                                    statement_type=statement.statement_type,
                                    dimension_data=dimension_data,
                                    form_type=filing.form_type,
                                    allow_create=allow_new_concepts,
                                )
                            )
                            if dimensional_concept_id:
                                dimensional_concept_mapping.setdefault(
                                    (item["concept"], concept), dimensional_concept_id
                                )
                                dimensional_concept_mapping.setdefault(
                                    (true_parent, concept), dimensional_concept_id
                                )
                        except Exception as e:
                            logger.warning(
                                f"Error dynamically creating dimensional concept {concept} for {item['concept']}: {e}"
                            )

                if dimensional_concept_id:
                    # Only create value record if there's an actual value
                    if has_value:
                        # Create dimensional value record linking to pre-created concept
                        self._create_dimensional_value_record(
                            dimensional_concept_id=dimensional_concept_id,
                            statement=statement,
                            filing=filing,
                            dimension_data=dimension_data,
                            replace_existing=replace_existing,
                            only_if_revised=only_if_revised,
                        )
                        processed_dimensional_count += 1
                    else:
                        # Log that we found dimensional metadata without value
                        metadata_fields = [
                            k
                            for k in dimension_data.keys()
                            if k not in ["dimensions", "dimension_details", "value"]
                        ]
                        if metadata_fields:
                            logger.debug(
                                f"Found dimensional metadata without value for {item['concept']} -> {concept}: {metadata_fields}"
                            )
                        processed_dimensional_count += 1
                else:
                    logger.warning(
                        f"Dimensional concept could not be resolved for {item['concept']} -> {concept}"
                    )
            except Exception as e:
                logger.warning(
                    f"Error processing dimensional data for {item['concept']}: {e}"
                )

        # Validate that no facts were lost
        self._validate_no_fact_loss(
            item, processed_dimensional_count, processed_metadata_count
        )

    def _row_has_slice(
        self, row_id: ObjectId, dimension_data: dict, form_type: str
    ) -> bool:
        """True when stored row *row_id* holds this fact's dimensional slice.

        A row without a stored signature (older data) is accepted as before.
        """
        want = _dim_sig(
            dimension_data.get("dimensions"), dimension_data.get("dimension_details")
        )
        cache = self.__dict__.setdefault("_row_slice_cache", {})
        if row_id not in cache:
            try:
                doc = self._get_concept_repo_by_form_type(
                    form_type
                ).collection.find_one({"_id": row_id}, {"dimension_signature": 1})
            except Exception:  # noqa: BLE001 - an unreadable row keeps the old behaviour
                doc = None
            cache[row_id] = (doc or {}).get("dimension_signature")
        have = cache[row_id]
        return not have or not want or slice_key(have) == slice_key(want)

    @staticmethod
    def _find_same_meaning_member(
        concept_repo: Any,
        company_cik: str,
        statement_type: str,
        parent_concept_id: Optional[ObjectId],
        segment_type: str,
        concept: str,
        parent_header: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """A row of the same parent and breakdown whose member means the same thing
        (``CommercialMember`` vs ``CommercialOperatingSegmentMember``), D-187."""
        if not parent_concept_id or not segment_type:
            return None
        if member_stem(concept) in _AGGREGATE_STEMS:
            return None
        query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "dimension_concept": True,
            "concept_id": parent_concept_id,
            "segment_type": segment_type,
            "parent_header": parent_header if parent_header else {"$in": [None, ""]},
        }
        try:
            rows = list(concept_repo.collection.find(query))
        except TypeError:  # a collection that cannot be searched this way
            return None
        matches = [
            row
            for row in rows
            if row.get("concept") != concept
            and same_member(row.get("concept"), concept)
            and "|" not in str(row.get("dimension_signature") or "")
        ]
        return matches[0] if len(matches) == 1 else None

    def _llm_same_member(
        self,
        concept_repo: Any,
        company_cik: str,
        statement_type: str,
        parent_concept_id: Optional[ObjectId],
        parent_header: Optional[str],
        concept: str,
        label: Optional[str],
        signature: str,
        reserved: set,
    ) -> Optional[Dict[str, Any]]:
        """Last resort before a new row: ask the LLM whether this member is a
        stored row of the same line item renamed (D-212)."""
        if not parent_concept_id or not signature or "|" in signature:
            return None
        if member_stem(concept) in _AGGREGATE_STEMS:
            return None
        cache = self.__dict__.setdefault("_member_llm_cache", {})
        key = (
            company_cik,
            statement_type,
            str(parent_concept_id),
            parent_header,
            concept,
        )
        if key in cache:
            return cache[key]
        query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": statement_type,
            "dimension_concept": True,
            "concept_id": parent_concept_id,
            "parent_header": parent_header if parent_header else {"$in": [None, ""]},
        }
        try:
            rows = list(concept_repo.collection.find(query))
        except TypeError:  # a collection that cannot be searched this way
            return None
        line_concepts = line_concepts_map(
            getattr(concept_repo.collection, "database", None),
            company_cik,
            statement_type,
        )
        candidates = [
            row
            for row in rows
            if row.get("concept") != concept
            and concept not in row_extra_concepts(row, line_concepts)
            and not is_polluted_path(row.get("path"))
            and "|" not in str(row.get("dimension_signature") or "")
            and str(row.get("dimension_signature") or "") not in reserved
            and member_stem(row.get("concept")) not in _AGGREGATE_STEMS
        ]
        found = None
        llm = self._member_llm() if candidates else None
        if llm is not None:
            parent = concept_repo.collection.find_one(
                {"_id": parent_concept_id}, {"label": 1}
            )
            found = pick_same_member(
                llm,
                parent_label=(parent or {}).get("label"),
                member=concept,
                label=label,
                signature=signature,
                candidates=candidates,
            )
            if found is not None:
                logger.info(
                    "member %s matched stored row %s (%s) by LLM",
                    concept,
                    found.get("concept"),
                    found.get("_id"),
                )
        cache[key] = found
        return found

    def _member_llm(self) -> Any:
        """The LLM for member matching, built once; None when it is off."""
        if "_member_llm_client" in self.__dict__:
            return self.__dict__["_member_llm_client"]
        client = None
        try:
            rt = runtime()
            if rt.member_llm_match_enabled():
                client = rt.build_llm(format_json=True)
        except Exception as exc:  # noqa: BLE001 - no LLM means no match
            logger.debug("member match LLM unavailable: %s", exc)
        self.__dict__["_member_llm_client"] = client
        return client

    @staticmethod
    def _path_under_header(
        concept_repo: Any,
        company_cik: str,
        statement_type: str,
        parent_header: Optional[str],
        path: Optional[str],
        parent_id: Any = None,
    ) -> Optional[str]:
        """Keep a member's path under the stored row of its grouping header (D-203).

        The hierarchy agent numbers members under the headers of its own filing,
        while a header stored by an earlier filing may sit at another path. The
        agent's choice of header stands; only the path follows the stored header:
        the next free slot under it.
        """
        if not (parent_header or parent_id is not None) or not path:
            return path
        if is_polluted_path(path):
            return path
        scope = {"cik": company_cik, "statement_type": statement_type}
        header = concept_repo.collection.find_one(
            {**scope, "concept": parent_header, "dimension_concept": {"$ne": True}},
            {"path": 1},
        )
        header_path = (header or {}).get("path")
        if not header_path and parent_id is not None:
            # no stored header: the member hangs on the row it breaks down
            header_path = (
                concept_repo.collection.find_one({"_id": parent_id}, {"path": 1}) or {}
            ).get("path")
        if not header_path or is_polluted_path(header_path):
            return path
        if path.startswith(header_path + "."):
            return path
        used = concept_repo.collection.distinct(
            "path",
            {**scope, "path": {"$regex": "^" + re.escape(header_path) + r"\.\d+$"}},
        )
        last = max((int(p.rsplit(".", 1)[1]) for p in used), default=0)
        return f"{header_path}.{last + 1:03d}"

    def _get_or_create_dimensional_concept(
        self,
        concept_id: ObjectId,
        company_cik: str,
        statement_type: str,
        dimension_data: dict,
        form_type: str = "10-K",
        assigned_path: Optional[str] = None,
        assigned_order_key: Optional[str] = None,
        parent_header: Optional[str] = None,
        alias_target: Optional[str] = None,
        allow_create: bool = True,
    ) -> Optional[ObjectId]:
        """
        Get existing dimensional concept or create new one using the appropriate repository based on form type.
        Always prioritizes existing concepts to avoid duplicates.

        SYNC BEHAVIOR FOR REPROCESSING:
        - If dimensional concept exists: REUSE IT (preserve existing, update path/order_key if assigned)
        - If dimensional concept doesn't exist: CREATE IT

        This ensures dimensional concepts follow the same sync pattern as regular concepts.
        """
        # Determine segment type and identifier
        segment_type, concept = self._determine_segment_info(dimension_data)
        _signature = _dim_sig(
            dimension_data.get("dimensions"), dimension_data.get("dimension_details")
        )

        # Create cache key for dimensional concepts with form type, parent concept ID,
        # parent_header, AND dimension_signature so multi-axis slices (e.g.
        # ProductAMember + ProductBMember) never collide in cache
        # with single-axis slices (ProductAMember alone).
        dimensional_key = ConceptKey(
            company_cik,
            statement_type,
            f"dim_{concept}_{concept_id}_{parent_header or ''}_{_signature}",
        )
        cache_key = (dimensional_key, form_type)

        # Get the appropriate concept repository based on form type
        concept_repo = self._get_concept_repo_by_form_type(form_type)

        # Check cache first
        if cache_key in self.concept_cache:
            logger.debug(f"Found dimensional concept in cache: {concept}")
            return self.concept_cache[cache_key]

        # D-212: the label a new row would get, so a member re-tagged on another
        # axis finds its row by label (the fact carries no "label" of its own)
        incoming_label = dimension_data.get("label") or _member_row_label(
            concept, dimension_data
        )
        existing = None
        _reserved = set(getattr(self, "_bundle_slice_signatures", ())) - {_signature}
        if alias_target:
            db_ref = getattr(concept_repo.collection, "database", None)
            alias_lids = matching_line_ids(
                db_ref, company_cik, statement_type, [alias_target]
            )
            or_clauses: list[Dict[str, Any]] = [{"concept": alias_target}]
            if alias_lids:
                or_clauses.append({"line_id": {"$in": alias_lids}})
                or_clauses.append({"merged_line_ids": {"$in": alias_lids}})
            alias_q: Dict[str, Any] = {
                "cik": company_cik,
                "statement_type": statement_type,
                "dimension_concept": True,
                "$or": or_clauses,
            }
            if concept_id:
                alias_q["concept_id"] = concept_id
            if parent_header:
                alias_q["parent_header"] = parent_header
            existing = concept_repo.collection.find_one(alias_q)
            if not existing and concept_id:
                alias_q.pop("parent_header", None)
                existing = concept_repo.collection.find_one(alias_q)
            # An alias names a renamed member; it must not pull in the row of another
            # slice that this filing also reports (the 2022 plan's row for the 2023 plan).
            _own = str((existing or {}).get("dimension_signature") or "")
            if (
                existing
                and _own
                and _own != _signature
                and _own in getattr(self, "_bundle_slice_signatures", ())
            ):
                existing = None

        parent_doc = (
            concept_repo.collection.find_one({"_id": concept_id}, {"path": 1})
            if concept_id
            else None
        )
        parent_path = str((parent_doc or {}).get("path") or "").strip()
        valid_parent_prefix = (
            f"{parent_path}."
            if parent_path and not is_polluted_path(parent_path)
            else None
        )

        if not existing:
            existing = concept_repo.find_dimensional_existing(
                company_cik,
                statement_type,
                segment_type,
                concept,
                concept_id,
                dimension_signature=_signature,
                parent_header=parent_header,
                label=incoming_label,
                reserved_signatures=_reserved,
            )
        if not existing and not alias_target:
            existing = self._find_same_meaning_member(
                concept_repo,
                company_cik,
                statement_type,
                concept_id,
                segment_type,
                concept,
                parent_header,
            )
        if not existing and not alias_target and allow_create:
            existing = self._llm_same_member(
                concept_repo,
                company_cik,
                statement_type,
                concept_id,
                parent_header,
                concept,
                incoming_label,
                _signature,
                _reserved,
            )
        if (
            existing
            and valid_parent_prefix
            and existing.get("path")
            and not str(existing.get("path")).startswith(valid_parent_prefix)
        ):
            # Legacy safety guard: never allow a parent (e.g. 017.005 CostsAndExpenses)
            # to write into a dimensional row placed under a different branch (e.g. 001.001 Revenues).
            existing = None

        parent_concept_name = dimension_data.get("concept_name")
        semantic_candidates = []
        candidate_finder = getattr(
            concept_repo, "find_dimensional_candidates_by_parent_name", None
        )
        if parent_concept_name and callable(candidate_finder):
            semantic_candidates = list(
                candidate_finder(
                    company_cik,
                    statement_type,
                    concept,
                    parent_concept_name,
                    _signature,
                    parent_header=parent_header,
                    label=incoming_label,
                )
                or []
            )
            if semantic_candidates and valid_parent_prefix:
                semantic_candidates = [
                    row
                    for row in semantic_candidates
                    if not row.get("path")
                    or str(row.get("path")).startswith(valid_parent_prefix)
                ]

        if semantic_candidates:
            candidate_ids = {row.get("_id") for row in semantic_candidates}
            if not existing or existing.get("_id") not in candidate_ids:
                same_placement = [
                    row
                    for row in semantic_candidates
                    if assigned_path
                    and row.get("path") == assigned_path
                    and (
                        not assigned_order_key
                        or row.get("order_key") == assigned_order_key
                    )
                ]
                if len(same_placement) == 1:
                    existing = same_placement[0]
                else:
                    # Prefer a stable, older ID when a stale parent reference
                    # left multiple identical rows. If the strict current-parent
                    # lookup succeeded, its result remains authoritative.
                    existing = min(
                        semantic_candidates,
                        key=lambda row: (
                            getattr(
                                getattr(row.get("_id"), "generation_time", None),
                                "timestamp",
                                lambda: float("inf"),
                            )(),
                            str(row.get("_id")),
                        ),
                    )
            # Only unplaced or polluted rows with matching label can be treated as duplicate
            duplicates = [
                row
                for row in semantic_candidates
                if row.get("_id") != existing.get("_id")
                and not is_polluted_path(row.get("path"))
                and row.get("path") in (None, "", "404", "555", existing.get("path"))
                and clean_label(row.get("label")) == clean_label(existing.get("label"))
            ]
            if duplicates and allow_create:
                self._coalesce_dimensional_concept_rows(
                    concept_repo,
                    self._get_value_repo_by_form_type(form_type),
                    existing["_id"],
                    duplicates,
                    company_cik,
                )

        if existing:
            dimensional_concept_id = existing["_id"]
            if not allow_create:
                # Freeze stored dimensional concept completely when --no-new-concept is active.
                self.concept_cache[cache_key] = dimensional_concept_id
                return dimensional_concept_id
            logger.debug(
                f"Reusing existing dimensional concept: {concept} (ID: {dimensional_concept_id})"
            )
            # If found, update the segment_type if it was determined differently this time
            if existing.get("segment_type") != segment_type:
                logger.debug(
                    f"Dimensional concept {concept} found with different segment_type: "
                    f"existing={existing.get('segment_type')}, determined={segment_type}. Using existing."
                )
            updates = {}
            # D-213: the latest filing names the row, older names go to aliases
            updates.update(
                name_updates(
                    existing,
                    {
                        "concept": concept,
                        "label": _member_row_label(concept, dimension_data),
                    },
                    incoming_is_newer(
                        getattr(
                            self._get_value_repo_by_form_type(form_type),
                            "collection",
                            None,
                        ),
                        dimensional_concept_id,
                        period_end(
                            dimension_data.get("end_date")
                            or dimension_data.get("period")
                        ),
                    ),
                )
            )
            if concept and concept != existing.get("concept"):
                record_row_concepts(
                    concept_repo.collection,
                    existing,
                    existing.get("concept"),
                    concept,
                )

            # Completely ignore 404/555 dimensional concepts: never change path/order_key/hide.
            if is_polluted_path(existing.get("path")):
                return existing["_id"]

            # When merging or reusing any concept, KEEP existing path and order_key AS IS!
            # Only set path/order_key if existing had NONE (unplaced legacy concept).
            if (
                not existing.get("path")
                and assigned_path
                and not is_polluted_path(assigned_path)
            ):
                updates["path"] = assigned_path
                updates["hierarchy_level"] = len(assigned_path.split(".")) - 1
                updates["level"] = updates["hierarchy_level"]
            if not existing.get("order_key") and assigned_order_key:
                updates["order_key"] = assigned_order_key
            _current = updates.get("path") or existing.get("path")
            _homed = self._path_under_header(
                concept_repo,
                company_cik,
                statement_type,
                parent_header or existing.get("parent_header"),
                _current,
                concept_id,
            )
            if _homed and _homed != _current:
                updates["path"] = _homed
                updates["hierarchy_level"] = len(_homed.split(".")) - 1
                updates["level"] = updates["hierarchy_level"]
            # Parent ObjectIds can change when a parent concept is promoted or
            # repaired. Keep this member attached to the current parent while
            # preserving its dimensional concept ID across filings.
            parent_doc = concept_repo.collection.find_one(
                {"_id": concept_id}, {"concept": 1, "path": 1}
            )
            parent_fields = parent_doc if isinstance(parent_doc, dict) else {}
            current_parent_name = parent_fields.get("concept") or parent_concept_name
            if existing.get("concept_id") != concept_id:
                updates["concept_id"] = concept_id
            if (
                current_parent_name
                and existing.get("concept_name") != current_parent_name
            ):
                updates["concept_name"] = current_parent_name
            if (
                current_parent_name
                and existing.get("parent_concept") != current_parent_name
            ):
                updates["parent_concept"] = current_parent_name
            if (
                parent_fields.get("path")
                and existing.get("parent_path") != parent_fields["path"]
            ):
                updates["parent_path"] = parent_fields["path"]
            if existing.get("dimension_signature") != _signature:
                updates["dimension_signature"] = _signature
            # Refresh the canonical row key when the parent id has changed.
            updates["row_key"] = row_key_str(
                {
                    "cik": company_cik,
                    "form_type": form_type,
                    "statement_type": statement_type,
                    "period": dimension_data.get("period"),
                    "concept": concept,
                    "concept_id": concept_id,
                    "concept_name": current_parent_name,
                    "dimensions": dimension_data.get("dimensions"),
                    "dimension_details": dimension_data.get("dimension_details"),
                }
            )
            # Persist parent_header if provided (so future lookups can distinguish
            # members under different grouping headers).
            if parent_header and not existing.get("parent_header"):
                updates["parent_header"] = parent_header
            if updates:
                concept_repo.collection.update_one(
                    {"_id": dimensional_concept_id}, {"$set": updates}
                )
        else:
            if not allow_create:
                logger.debug(
                    f"no-new-concept: skipping unstored dimensional concept {concept} "
                    f"for {company_cik} {statement_type}"
                )
                return None
            # Only create new dimensional concept if it doesn't exist
            logger.debug(f"Creating new dimensional concept: {concept}")
            dimensional_concept_id = self._create_dimensional_concept(
                concept_id,
                company_cik,
                statement_type,
                dimension_data,
                segment_type,
                concept,
                form_type,
                assigned_path=assigned_path,
                assigned_order_key=assigned_order_key,
                parent_header=parent_header,
            )
            # the repository may hand back a stored row (same member found by
            # its own lookup): that row keeps hanging under its header (D-203)
            stored = concept_repo.collection.find_one(
                {"_id": dimensional_concept_id}, {"path": 1, "parent_header": 1}
            )
            if stored and stored.get("path"):
                homed = self._path_under_header(
                    concept_repo,
                    company_cik,
                    statement_type,
                    parent_header or stored.get("parent_header"),
                    stored["path"],
                    concept_id,
                )
                if homed and homed != stored["path"]:
                    depth = len(homed.split(".")) - 1
                    concept_repo.collection.update_one(
                        {"_id": dimensional_concept_id},
                        {
                            "$set": {
                                "path": homed,
                                "hierarchy_level": depth,
                                "level": depth,
                            }
                        },
                    )

        # Cache the result
        self.concept_cache[cache_key] = dimensional_concept_id
        return dimensional_concept_id

    def _coalesce_dimensional_concept_rows(
        self,
        concept_repo: "Any",
        value_repo: "Any",
        winner_id: ObjectId,
        duplicate_rows: list[dict],
        company_cik: str,
    ) -> None:
        """Merge stale-parent copies into the canonical dimensional row.

        Candidates have already been matched on company, statement, member,
        semantic parent name, grouping header, and recomputed dimension slice.
        Move their value history before deleting duplicate concept documents;
        same-period collisions keep the winner's value, matching the existing
        concept-promotion policy.
        """
        values = value_repo.collection
        moved = dropped = removed_rows = 0
        winner_doc = concept_repo.collection.find_one({"_id": winner_id})
        winner_label = clean_label((winner_doc or {}).get("label"))
        for duplicate in duplicate_rows:
            duplicate_id = duplicate.get("_id")
            if not duplicate_id or duplicate_id == winner_id:
                continue
            dup_path = duplicate.get("path")
            # Hard refusal: Placed concepts are structural hierarchy rows and must NEVER be deleted or coalesced!
            if not is_polluted_path(dup_path) and dup_path not in (
                None,
                "",
                "404",
                "555",
            ):
                logger.warning(
                    "Refusing to coalesce placed concept %s (path %s, label %r) into %s",
                    duplicate_id,
                    dup_path,
                    duplicate.get("label"),
                    winner_id,
                )
                continue
            dup_label = clean_label(duplicate.get("label"))
            if winner_label and dup_label and winner_label != dup_label:
                logger.warning(
                    "Refusing to coalesce concept %s (label %r) into %s (label %r): labels differ",
                    duplicate_id,
                    duplicate.get("label"),
                    winner_id,
                    (winner_doc or {}).get("label"),
                )
                continue
            # decided before the values move: afterwards both rows hold the same periods
            duplicate_is_newer = row_is_newer(values, winner_id, duplicate_id)
            old_values = list(
                values.find(
                    {
                        "$or": [
                            {"dimensional_concept_id": duplicate_id},
                            {"concept_id": duplicate_id},
                        ],
                    }
                )
            )
            for value in old_values:
                reporting_period = value.get("reporting_period") or {}
                collision_query = {
                    "cik": value.get("cik") or company_cik,
                    "$or": [
                        {"concept_id": winner_id},
                        {"dimensional_concept_id": winner_id},
                    ],
                }
                if reporting_period.get("fiscal_year") is not None:
                    collision_query["reporting_period.fiscal_year"] = reporting_period[
                        "fiscal_year"
                    ]
                if reporting_period.get("quarter") is not None:
                    collision_query["reporting_period.quarter"] = reporting_period[
                        "quarter"
                    ]
                collision = (
                    values.find_one(collision_query)
                    if reporting_period.get("fiscal_year") is not None
                    else None
                )
                if collision and collision.get("_id") != value.get("_id"):
                    values.delete_one({"_id": value["_id"]})
                    dropped += 1
                else:
                    try:
                        values.update_one(
                            {"_id": value["_id"]},
                            {
                                "$set": {
                                    "concept_id": winner_id,
                                },
                                "$unset": {
                                    "dimensional_concept_id": "",
                                },
                            },
                        )
                        moved += 1
                    except runtime().duplicate_key_error:
                        values.delete_one({"_id": value["_id"]})
                        dropped += 1

            # Safety check: do NOT delete if any value still references duplicate_id
            count_fn = getattr(values, "count_documents", None)
            remaining_vals = (
                count_fn(
                    {
                        "$or": [
                            {"concept_id": duplicate_id},
                            {"dimensional_concept_id": duplicate_id},
                        ]
                    }
                )
                if callable(count_fn)
                else 0
            )
            if isinstance(remaining_vals, int) and remaining_vals > 0:
                logger.error(
                    "Refusing to delete concept %s because %s value(s) still point to it!",
                    duplicate_id,
                    remaining_vals,
                )
            else:
                # D-213: the kept row keeps every name the duplicate was known by
                kept = concept_repo.collection.find_one({"_id": winner_id})
                apply_names(
                    concept_repo.collection,
                    winner_id,
                    kept if isinstance(kept, dict) else {},
                    duplicate,
                    duplicate_is_newer,
                )
                deleted = concept_repo.collection.delete_one({"_id": duplicate_id})
                removed_rows += bool(getattr(deleted, "deleted_count", 0))

        if removed_rows:
            logger.warning(
                "Coalesced %s duplicate dimensional row(s) for CIK %s into %s "
                "(moved %s values, dropped %s same-period duplicate values)",
                removed_rows,
                company_cik,
                winner_id,
                moved,
                dropped,
            )

    def _create_dimensional_concept(
        self,
        concept_id: ObjectId,
        company_cik: str,
        statement_type: str,
        dimension_data: dict,
        segment_type: str,
        concept: str,
        form_type: str = "10-K",
        assigned_path: Optional[str] = None,
        assigned_order_key: Optional[str] = None,
        parent_header: Optional[str] = None,
    ) -> ObjectId:
        """Create a new dimensional concept document using the appropriate repository based on form type."""
        # Get the appropriate concept repository based on form type
        concept_repo = self._get_concept_repo_by_form_type(form_type)

        # Get parent concept to fetch its path
        parent_concept = concept_repo.collection.find_one({"_id": concept_id})
        parent_concept_path = parent_concept.get("path", "") if parent_concept else ""

        # The hierarchy agent owns placement.  Use ONLY the agent-provided
        # path/order_key — never invent one deterministically.  An unresolved
        # member is left unplaced (None); the agent's check_hierarchy() critic
        # reports it so it is fixed before finalize.
        path = self._path_under_header(
            concept_repo,
            company_cik,
            statement_type,
            parent_header,
            assigned_path,
            concept_id,
        )
        order_key = assigned_order_key

        # Create base dimensional concept document using ConceptDocument with dimension_concept=True
        dimensional_concept_doc = ConceptDocument(
            company_cik=company_cik,
            statement_type=statement_type,
            concept=concept,
            form_type=form_type,  # Add form_type to dimensional concepts
            path=path,
            order_key=order_key,
            dimension_concept=True,
            concept_id=concept_id,  # Store parent concept ID (use correct field name in ConceptDocument)
            segment_type=segment_type,
        )

        # label from the axis of the row's own member, not a wrapper axis
        dimensional_concept_doc.label = _member_row_label(concept, dimension_data)

        # For typed-date concepts the member has no label at all; build one from
        # the fact label (e.g. "Revenue, Remaining Performance Obligation, Percentage")
        # and the date qualifier so the UI shows something meaningful.
        if not dimensional_concept_doc.label:
            import re as _re2

            _date_match = _re2.search(
                r"(\d{4}-\d{2}-\d{2})$", dimensional_concept_doc.concept or ""
            )
            if _date_match:
                date_str = _date_match.group(1)
                base_label = (
                    dimension_data.get("fact_label")
                    or dimension_data.get("label")
                    or "Revenue Remaining Performance Obligation"
                )
                dimensional_concept_doc.label = f"{base_label} ({date_str})"

        # The `concept` parameter is already correct — do NOT overwrite it from dimension_details,
        # which would pick the wrong axis for dual-axis facts (regression fix).

        # Labels come straight from the taxonomy linkbase and carry XBRL
        # presentation tags ("Rest Of World [Member]", "Rest of Asia Pacific
        # Segment [Member]").  Clean them before the row is written.
        if not dimensional_concept_doc.label and concept:
            import re as _re3

            local_name = str(concept).split(":")[-1]
            if local_name.endswith("Member"):
                local_name = local_name[:-6]
            dimensional_concept_doc.label = _re3.sub(
                r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])",
                " ",
                local_name,
            ).strip()
        if dimensional_concept_doc.label:
            dimensional_concept_doc.label = clean_label(dimensional_concept_doc.label)

        # Store new dimensional data fields
        dimensional_fields = {
            "context_id": dimension_data.get("context_id"),
            "unit_id": dimension_data.get("unit_id"),
            "period": dimension_data.get("period"),
            "concept_name": dimension_data.get("concept_name"),
            "fact_label": dimension_data.get("fact_label"),
            "dimensions": dimension_data.get("dimensions"),
            "dimension_details": dimension_data.get("dimension_details"),
        }

        # Set only non-null new fields
        for field_name, field_value in dimensional_fields.items():
            if field_value is not None:
                setattr(dimensional_concept_doc, field_name, field_value)

        # Parent linkage + canonical identity.  The member name alone cannot
        # identify this row (the same member is a child of Revenues and of
        # CostOfRevenue), so stamp the parent and the full identity here — the
        # hierarchy layer reads both back and must never have to guess a parent
        # from the concept name.
        dimensional_concept_doc.parent_concept = (
            parent_concept.get("concept") if parent_concept else None
        ) or dimension_data.get("concept_name")
        dimensional_concept_doc.parent_path = parent_concept_path or None
        # Stamp parent_header so dim members under custom grouping headers
        # are identifiable as distinct from bare members under the same parent.
        if parent_header:
            dimensional_concept_doc.parent_header = parent_header
        dimensional_concept_doc.dimension_signature = _dim_sig(
            dimension_data.get("dimensions"), dimension_data.get("dimension_details")
        )
        dimensional_concept_doc.row_key = row_key_str(
            {
                "cik": company_cik,
                "form_type": form_type,
                "statement_type": statement_type,
                "period": dimension_data.get("period"),
                "concept": concept,
                "concept_id": concept_id,
                "concept_name": dimension_data.get("concept_name"),
                "dimensions": dimension_data.get("dimensions"),
                "dimension_details": dimension_data.get("dimension_details"),
            }
        )

        # Use the appropriate repository for insertion with duplicate prevention
        duplicate_manager = DuplicatePreventionManager(self.config, concept_repo)
        dimensional_concept_id = duplicate_manager.safe_insert_concept(
            dimensional_concept_doc,
            reserved_signatures=set(getattr(self, "_bundle_slice_signatures", ()))
            - {str(dimensional_concept_doc.dimension_signature or "")},
        )

        if dimensional_concept_id is None:
            # Fallback to finding existing with enhanced parameters
            context_id = dimension_data.get("context_id")
            existing = concept_repo.find_dimensional_existing(
                company_cik,
                statement_type,
                segment_type,
                concept,
                concept_id,
                context_id,
            )
            if existing:
                logger.warning(
                    f"Using existing dimensional concept for {concept} (parent: {concept_id}, context: {context_id})"
                )
                dimensional_concept_id = existing["_id"]
            else:
                raise ValueError(
                    f"Failed to create dimensional concept: {segment_type} - {concept}"
                )

        # Log creation with original concept if available
        original_concept = dimension_data.get("concept_name", concept)
        logger.debug(
            f"Created dimensional concept: {segment_type} - {original_concept} (path: {path}, order: {order_key})"
        )
        return dimensional_concept_id
