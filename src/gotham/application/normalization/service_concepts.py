"""``FinancialNormalizationService``: concept rows: lookup, aliases, creation and promotion (D-144).

Methods moved verbatim from ``service.py``; the service class there combines
this mixin with the others.
"""

from datetime import datetime
import re
from typing import Any, Dict, Optional

from bson import ObjectId

from gotham.application.normalization.duplicate_prevention import (
    DuplicatePreventionManager,
)
from gotham.application.normalization.service_base import (
    ServiceMixinBase,
    logger,
)
from gotham.application.normalization.row_naming import (
    apply_names,
    incoming_is_newer,
    name_updates,
    record_row_concepts,
)
from gotham.domain.concepts.canonical import canonical_concept
from gotham.domain.concepts.labels import clean_label
from gotham.domain.concepts.primary_name import period_end
from gotham.domain.concepts.row_identity import is_polluted_path
from gotham.domain.concepts.line_match import BY_FIGURES
from gotham.domain.statements.models import (
    ConceptDocument,
    ConceptKey,
)


class ConceptMixin(ServiceMixinBase):
    """Mixin of ``FinancialNormalizationService``: concept rows: lookup, aliases, creation and promotion."""

    def _get_or_create_concept(
        self,
        cik: str,
        statement_type: str,
        item: dict,
        form_type: str = "10-K",
        allow_create: bool = True,
        accession: Optional[str] = None,
    ) -> Optional[ObjectId]:
        """
        Get existing concept or create new one using the appropriate repository based on form type.
        Always prioritizes existing concepts to avoid duplicates and maintain consistency.

        SYNC BEHAVIOR FOR REPROCESSING:
        - If concept exists in database: REUSE IT (preserve existing concept with all its properties)
        - If concept doesn't exist: CREATE IT

        This ensures that when all values are deleted but concepts remain for any statement,
        we keep those concepts as-is and only add new values to them during reprocessing.
        """
        if item.get("concept", "").split(":")[-1].endswith("Abstract"):
            return None
        # Preserve abstract=True for custom: grouping headers; force False for all others.
        if not item.get("concept", "").startswith("custom:"):
            item["abstract"] = False

        # ``custom:`` grouping headers are identified by (name, parent): the same
        # header exists under several line items, so name-only matching would
        # collapse them into a single row and orphan every other parent.
        parent_scope = (
            item.get("parent_concept")
            if item.get("concept", "").startswith("custom:")
            else None
        )

        concept_key = ConceptKey(cik, statement_type, item["concept"])

        # Get the appropriate concept repository based on form type
        concept_repo = self._get_concept_repo_by_form_type(form_type)

        # Agent-decided concept equivalence: when the concept-resolution agent
        # (or a stored alias decision) judged this incoming concept name to be
        # the SAME economic line item as an already-stored concept under a
        # different tag, we must NOT create a duplicate row — the values attach
        # to the existing concept instead.
        alias_target = self._resolve_concept_alias(
            cik, statement_type, item, form_type, concept_repo
        )
        match = item.get("_line_match")
        if match is not None and match.row_id and match.reason in BY_FIGURES:
            # the filing's own repeated figures say which row this is; a decision by
            # name is older: filers move a tag from one line to another (D-277)
            alias_target = None
        if alias_target:
            logger.info(
                f"Concept '{item['concept']}' resolved by alias to '{alias_target}' "
                f"for {cik} {statement_type} — reusing existing concept (no duplicate)"
            )
            existing = concept_repo.find_existing(
                cik,
                statement_type,
                alias_target,
                dimension_concept=item.get("dimension", False),
            )
            if existing:
                concept_id = existing["_id"]
                if allow_create:
                    # D-213: the latest filing names the row, whatever matched it
                    names = name_updates(
                        existing,
                        {"concept": item.get("concept"), "label": item.get("label")},
                        incoming_is_newer(
                            getattr(
                                self._get_value_repo_by_form_type(form_type),
                                "collection",
                                None,
                            ),
                            concept_id,
                            period_end(item.get("end_date") or item.get("period")),
                        ),
                    )
                    if names:
                        concept_repo.collection.update_one(
                            {"_id": concept_id}, {"$set": names}
                        )
                    record_row_concepts(
                        concept_repo.collection,
                        existing,
                        existing.get("concept"),
                        item.get("concept"),
                    )
                logger.debug(
                    f"Alias reuse: {item['concept']} -> {alias_target} "
                    f"(ID: {concept_id}), skipping separate creation"
                )
                self.concept_cache[(concept_key, form_type, parent_scope)] = concept_id
                return concept_id
            # Target concept is gone (deleted/migrated): fall through unless
            # new-concept creation is disabled.
            if not allow_create:
                logger.debug(
                    f"no-new-concept: alias target '{alias_target}' not found for "
                    f"{cik} {statement_type}; skipping '{item['concept']}'"
                )
                return None
            logger.warning(
                f"Alias target '{alias_target}' not found for {cik} {statement_type} "
                f"— creating '{item['concept']}' as its own concept"
            )

        # Check cache first (make cache form-type specific; headers also scoped by parent)
        cache_key = (concept_key, form_type, parent_scope)
        if cache_key in self.concept_cache:
            logger.debug(f"Found concept in cache: {item['concept']}")
            return self.concept_cache[cache_key]

        if match is not None:
            # D-236: decided from the figures, together with the filing's other lines
            existing = (
                concept_repo.find_by_id(match.row_id)
                if match.row_id is not None
                else None
            )
        else:
            existing = concept_repo.find_existing(
                cik,
                statement_type,
                item["concept"],
                dimension_concept=item.get("dimension", False),
                parent_concept=parent_scope,
                label=None if item.get("_label_shared") else item.get("label"),
                label_parent=item.get("parent_concept"),
                reserved_concepts=getattr(self, "_bundle_concepts", None),
            )
        adopted_legacy_header = False
        if existing is None and parent_scope is not None:
            # An unplaced custom grouping header (or one already standing at the
            # incoming path) is adopted in place rather than duplicated.
            legacy_query: Dict[str, Any] = {
                "cik": cik,
                "statement_type": statement_type,
                "concept": item["concept"],
                "dimension_concept": item.get("dimension", False),
            }
            legacy_rows = list(concept_repo.collection.find(legacy_query))
            same_path = [
                row
                for row in legacy_rows
                if item.get("path") and row.get("path") == item.get("path")
            ]
            unplaced = [row for row in legacy_rows if not row.get("path")]
            if len(same_path) == 1:
                existing = same_path[0]
            elif len(unplaced) == 1:
                existing = unplaced[0]
            elif len(unplaced) > 1:
                raise ValueError(
                    f"Ambiguous legacy custom concept {item['concept']!r}: "
                    f"{len(unplaced)} unplaced rows exist for {cik} "
                    f"{statement_type}; refusing to insert another duplicate"
                )
            adopted_legacy_header = existing is not None

        if existing:
            concept_id = existing["_id"]
            incoming_concept = item.get("concept")
            if not allow_create:
                # Freeze stored hierarchy completely when --no-new-concept is active.
                self.concept_cache[cache_key] = concept_id
                return concept_id
            if adopted_legacy_header:
                # Repair the legacy custom header's placement in place.
                placement = {
                    key: item[key]
                    for key in ("path", "order_key", "hierarchy_level", "level")
                    if item.get(key) is not None
                }
                if placement:
                    concept_repo.collection.update_one(
                        {"_id": concept_id}, {"$set": placement}
                    )
                logger.info(
                    "Adopted legacy custom concept %s under %s "
                    "for %s %s (ID %s); skipped duplicate creation",
                    item["concept"],
                    parent_scope,
                    cik,
                    statement_type,
                    concept_id,
                )
            else:
                # Self-heal / in-place update of concept document:
                # - Reuses existing concept_id
                # - Updates label if cleaned incoming label differs
                # - Updates form_type if provided and differs
                # - Adds both existing concept and incoming concept to aliases array
                # - Updates updated_at timestamp
                # - Keeps path and order_key strictly frozen!
                update_fields: Dict[str, Any] = {"updated_at": datetime.utcnow()}
                # D-213: the latest filing names the row, older names go to aliases
                update_fields.update(
                    name_updates(
                        existing,
                        {"concept": item.get("concept"), "label": item.get("label")},
                        incoming_is_newer(
                            getattr(
                                self._get_value_repo_by_form_type(form_type),
                                "collection",
                                None,
                            ),
                            concept_id,
                            period_end(item.get("end_date") or item.get("period")),
                        ),
                    )
                )

                if form_type and form_type != existing.get("form_type"):
                    update_fields["form_type"] = form_type

                incoming_concept = item.get("concept")

                # Completely ignore 404/555 concepts: never modify their path/order_key/hide.
                if is_polluted_path(existing.get("path")):
                    self.concept_cache[cache_key] = concept_id
                    return concept_id

                # Fill missing path/order_key only if existing had NONE (unplaced).
                inc_path = item.get("path")
                if (
                    inc_path
                    and not is_polluted_path(inc_path)
                    and not existing.get("path")
                ):
                    update_fields["path"] = inc_path
                    update_fields["hierarchy_level"] = len(str(inc_path).split(".")) - 1
                    update_fields["level"] = update_fields["hierarchy_level"]
                    if item.get("order_key") and not existing.get("order_key"):
                        update_fields["order_key"] = item["order_key"]

                update_op: Dict[str, Any] = {"$set": update_fields}

                concept_repo.collection.update_one({"_id": concept_id}, update_op)
                if incoming_concept and incoming_concept != existing.get("concept"):
                    record_row_concepts(
                        concept_repo.collection,
                        existing,
                        existing.get("concept"),
                        incoming_concept,
                    )
            logger.debug(
                f"Reusing existing concept: {incoming_concept} (ID: {concept_id}) - updated in-place"
            )
        else:
            if not allow_create:
                logger.debug(
                    f"no-new-concept: skipping unstored concept {item['concept']} "
                    f"for {cik} {statement_type}"
                )
                return None
            # Only create new concept if it doesn't exist
            logger.debug(f"Creating new concept: {item['concept']}")
            concept_id = self._create_concept(cik, statement_type, item, form_type)

        # Cache the result with form type
        self.concept_cache[cache_key] = concept_id
        return concept_id

    def _resolve_concept_alias(
        self,
        cik: str,
        statement_type: str,
        item: dict,
        form_type: str,
        concept_repo: "Any" = None,
    ) -> Optional[str]:
        """Return the alias target concept name for an incoming concept, if one
        has been decided in-memory this run via ``_concept_target``."""
        target = item.get("_concept_target")
        if target:
            return target if isinstance(target, str) and target else None
        return None

    # ------------------------------------------------------------------ #
    # Newest-period concept promotion
    # ------------------------------------------------------------------ #
    def promote_concept(
        self,
        cik: str,
        statement_type: str,
        form_type: str,
        from_concept: str,
        to_concept: str,
        *,
        winner_item: Optional[dict] = None,
        children: Optional[list] = None,
    ) -> dict:
        """Newest-period concept wins: move ALL values of ``from_concept`` onto
        ``to_concept`` and hard-delete the ``from_concept`` concept row.

        Historical values are never dropped: each value row is repointed to the
        winner's concept ``_id``.  The only exception is a genuine same-period
        duplicate — the value collections have a unique key
        (cik, concept_id, fiscal_year, quarter), so if the winner already holds
        the exact period the loser's redundant row cannot coexist and is
        removed (the winner's row is kept).  That is reported as
        ``duplicate_values_dropped`` in the receipt.

        The delete of the losing concept row is the very last step, so a crash
        at any point can be retried safely.

        Scope is a single form type: a 10-Q promotion only ever touches the
        quarterly collections and a 10-K promotion only the annual ones.  The
        two never influence each other.

        Returns a small receipt (counts) for logging/audit.
        """
        receipt = {
            "cik": cik,
            "statement_type": statement_type,
            "form_type": form_type,
            "from_concept": from_concept,
            "to_concept": to_concept,
            "values_moved": 0,
            "duplicate_values_dropped": 0,
            "dimensional_children_moved": 0,
            "unplaced_children": [],
            "deleted": False,
            "skipped": None,
        }
        if not from_concept or not to_concept or from_concept == to_concept:
            receipt["skipped"] = "invalid_names"
            return receipt

        concept_repo = self._get_concept_repo_by_form_type(form_type)
        value_repo = self._get_value_repo_by_form_type(form_type)

        loser = concept_repo.find_existing(
            cik, statement_type, from_concept, dimension_concept=False
        )
        is_dim_promo = False
        if not loser:
            loser = concept_repo.find_existing(
                cik, statement_type, from_concept, dimension_concept=True
            )
            if loser:
                is_dim_promo = True
        if not loser:
            # Already promoted (or never existed): make sure the old tag still
            # resolves to the winner, then stop.  Idempotent retry path.
            receipt["skipped"] = "from_concept_absent"
            return receipt

        winner = concept_repo.find_existing(
            cik, statement_type, to_concept, dimension_concept=is_dim_promo
        )
        winner_created = False
        # one row under both names (a tag that changed only its capitals) is renamed too
        if not winner or winner["_id"] == loser["_id"]:
            # IN-PLACE ID-BASED UPDATE:
            # When the target tag does not already exist as a separate row in the DB,
            # update the stored concept row in-place by its _id.
            # Its _id, path, order_key, hierarchy_level, and all values pointing to it
            # remain completely untouched — zero movement, zero collision, zero deletion.
            # the promoted tag is the newest: it names the row, the old tag is an alias
            update_fields: dict[str, Any] = name_updates(
                loser,
                {
                    "concept": to_concept,
                    "label": (winner_item or {}).get("label") or loser.get("label"),
                },
                True,
            )
            update_fields.setdefault("concept", to_concept)
            concept_repo.collection.update_one(
                {"_id": loser["_id"]},
                {"$set": update_fields},
            )
            record_row_concepts(
                concept_repo.collection,
                loser,
                loser.get("concept"),
                to_concept,
            )
            receipt["values_moved"] = 0
            receipt["deleted"] = False
            receipt["in_place_updated"] = True
            return receipt
        winner_id = winner["_id"]

        # 1) MOVE values — repoint, never delete.  The value collection has a
        #    unique key (cik, concept_id, fiscal_year, quarter), so if the
        #    winner already holds the same period the bulk repoint trips it;
        #    fall back to a per-row move that keeps the winner's row and drops
        #    only the genuine same-period duplicate.
        try:
            moved = value_repo.collection.update_many(
                {
                    "$or": [
                        {"concept_id": loser["_id"]},
                        {"dimensional_concept_id": loser["_id"]},
                    ]
                },
                {
                    "$set": {"concept_id": winner_id},
                    "$unset": {"dimensional_concept_id": ""},
                },
            )
            receipt["values_moved"] = getattr(moved, "modified_count", 0)
        except Exception as exc:  # noqa: BLE001 — likely a unique-key collision
            logger.info(
                "Concept promotion %s -> %s: bulk value move hit %s; "
                "retrying collision-safe",
                from_concept,
                to_concept,
                type(exc).__name__,
            )
            moved_count, dropped = self._move_values_collision_safe(
                value_repo, loser["_id"], winner_id, cik
            )
            receipt["values_moved"] = moved_count
            receipt["duplicate_values_dropped"] = dropped

        # 2) Re-parent the loser's dimensional children under the winner.  Their
        #    new PATH is owned by the hierarchy agent (move_row + preview); this
        #    is a mechanical identity repair only — it NEVER invents a path.  A
        #    child the agent did not place keeps its existing path and is
        #    reported loudly so it can be fixed.
        # The winner will take over the loser's slot (see step 4b), so the
        # children re-parent onto that same path.
        winner_path = str(winner.get("path") or loser.get("path") or "")
        plan_by_child: dict[str, dict] = {}
        for ch in children or []:
            if isinstance(ch, dict) and ch.get("concept"):
                plan_by_child.setdefault(str(ch["concept"]), ch)
        moved_children = 0
        unplaced_children: list[str] = []
        loser_path = str(loser.get("path") or "").strip()
        dim_children = (
            list(
                concept_repo.collection.find(
                    {
                        "cik": cik,
                        "statement_type": statement_type,
                        "dimension_concept": True,
                        "path": {"$regex": f"^{re.escape(loser_path)}\\."},
                    }
                )
            )
            if loser_path and not is_polluted_path(loser_path)
            else []
        )
        for child in dim_children:
            plan = plan_by_child.get(str(child.get("concept")))
            fields: Dict[str, Any] = {
                "concept_name": to_concept,
            }
            if plan and plan.get("path"):
                new_path = str(plan["path"])
                fields["path"] = new_path
                fields["hierarchy_level"] = len(new_path.split(".")) - 1
                fields["level"] = fields["hierarchy_level"]
                if plan.get("order_key"):
                    fields["order_key"] = plan["order_key"]
                if plan.get("parent_header"):
                    fields["parent_header"] = plan["parent_header"]
            else:
                unplaced_children.append(str(child.get("concept")))
            concept_repo.collection.update_one({"_id": child["_id"]}, {"$set": fields})
            if winner.get("line_id") and child.get("line_id"):
                db_ref = getattr(concept_repo.collection, "database", None)
                if db_ref is not None:
                    try:
                        db_ref["company_lines"].update_one(
                            {"line_id": str(child["line_id"])},
                            {"$set": {"breakdown_of": str(winner["line_id"])}},
                        )
                    except Exception:
                        pass
            moved_children += 1
        receipt["dimensional_children_moved"] = moved_children
        if unplaced_children:
            receipt["unplaced_children"] = unplaced_children
            logger.error(
                "Concept promotion %s -> %s left %d dimensional child(ren) "
                "without an agent-placed path (kept their existing path): %s",
                from_concept,
                to_concept,
                len(unplaced_children),
                unplaced_children,
            )

        # 2b) Non-dimensional rows hanging directly under the loser (matched by
        #     the loser's ``path`` prefix) — most importantly custom grouping
        #     headers — follow the promotion: drop stale duplicates already
        #     present under ``winner_path``, and repath any remaining child when
        #     ``winner_path`` differs from ``loser_path``.
        stale_deleted = 0
        reparented = 0
        loser_path = str(loser.get("path") or "").strip()
        if loser_path and not is_polluted_path(loser_path):
            direct_child_rx = f"^{re.escape(loser_path)}\\.[^.]+$"
            for row in list(
                concept_repo.collection.find(
                    {
                        "cik": cik,
                        "statement_type": statement_type,
                        "path": {"$regex": direct_child_rx},
                        "dimension_concept": {"$ne": True},
                    }
                )
            ):
                fresh_query: Dict[str, Any] = {
                    "cik": cik,
                    "statement_type": statement_type,
                    "concept": row.get("concept"),
                    "dimension_concept": {"$ne": True},
                    "_id": {"$ne": row["_id"]},
                }
                if winner_path and not is_polluted_path(winner_path):
                    fresh_query["path"] = {
                        "$regex": f"^{re.escape(winner_path)}\\.[^.]+$"
                    }
                fresh = concept_repo.collection.find_one(fresh_query)
                if fresh:
                    apply_names(
                        concept_repo.collection, fresh["_id"], fresh, row, False
                    )
                    concept_repo.collection.delete_one({"_id": row["_id"]})
                    stale_deleted += 1
                else:
                    row_path = str(row.get("path") or "")
                    if (
                        winner_path
                        and not is_polluted_path(winner_path)
                        and winner_path != loser_path
                        and row_path.startswith(f"{loser_path}.")
                    ):
                        suffix = row_path[len(loser_path) + 1 :]
                        new_child_path = f"{winner_path}.{suffix}"
                        depth = len(new_child_path.split(".")) - 1
                        concept_repo.collection.update_one(
                            {"_id": row["_id"]},
                            {
                                "$set": {
                                    "path": new_child_path,
                                    "hierarchy_level": depth,
                                    "level": depth,
                                }
                            },
                        )
                    reparented += 1
        receipt["children_reparented"] = reparented
        receipt["stale_children_deleted"] = stale_deleted

        # 4) Hard-delete the losing concept row only if NO values remain pointing to it!
        count_fn = getattr(value_repo.collection, "count_documents", None)
        remaining = (
            count_fn(
                {
                    "$or": [
                        {"concept_id": loser["_id"]},
                        {"dimensional_concept_id": loser["_id"]},
                    ]
                }
            )
            if callable(count_fn)
            else 0
        )
        if isinstance(remaining, int) and remaining > 0:
            logger.error(
                "promote_concept: REFUSING to delete concept %s (%s) because %s value(s) still point to it!",
                loser["_id"],
                from_concept,
                remaining,
            )
            receipt["deleted"] = False
        else:
            # D-213: the winner (the newest tag) keeps its name and label and
            # every name the loser was known by
            apply_names(
                concept_repo.collection,
                winner_id,
                winner,
                {**loser, "concept": from_concept},
                False,
            )
            deleted = concept_repo.collection.delete_one({"_id": loser["_id"]})
            receipt["deleted"] = bool(getattr(deleted, "deleted_count", 0))

        # 4b) A freshly-created winner was inserted unplaced; the loser's slot
        #     is free now, so hand it over so the line item keeps its position.
        #     An already-existing winner keeps its own placement untouched.
        if winner_created and loser.get("path"):
            loser_path = str(loser["path"])
            concept_repo.collection.update_one(
                {"_id": winner_id},
                {
                    "$set": {
                        "path": loser_path,
                        "order_key": loser.get("order_key"),
                        "hierarchy_level": len(loser_path.split(".")) - 1,
                        "level": len(loser_path.split(".")) - 1,
                    }
                },
            )

        # 5) Drop stale in-process concept-id cache entries for the loser.
        self._invalidate_concept_cache(cik, statement_type, from_concept, form_type)

        logger.info(
            "Concept promotion %s -> %s for %s %s/%s: moved %s value(s), "
            "re-parented %s dimensional child(ren), deleted loser=%s",
            from_concept,
            to_concept,
            cik,
            statement_type,
            form_type,
            receipt["values_moved"],
            receipt["dimensional_children_moved"],
            receipt["deleted"],
        )
        return receipt

    def _move_values_collision_safe(
        self,
        value_repo: "Any",
        loser_id: ObjectId,
        winner_id: ObjectId,
        cik: str,
    ) -> tuple[int, int]:
        """Repoint each remaining loser value onto the winner.

        When the winner already has a value for the same period (the unique
        key that would collide), the loser's row is a genuine same-period
        duplicate: the winner's row is kept and only the duplicate is removed.
        Returns ``(moved, duplicates_removed)``.
        """
        moved = 0
        dropped = 0
        for doc in list(value_repo.collection.find({"concept_id": loser_id})):
            reporting_period = doc.get("reporting_period") or {}
            query = {
                "concept_id": winner_id,
                "cik": cik,
                "dimension_value": {"$ne": True},
                "reporting_period.fiscal_year": reporting_period.get("fiscal_year"),
            }
            if reporting_period.get("quarter") is not None:
                query["reporting_period.quarter"] = reporting_period.get("quarter")
            if value_repo.collection.find_one(query):
                value_repo.collection.delete_one({"_id": doc["_id"]})
                dropped += 1
            else:
                value_repo.collection.update_one(
                    {"_id": doc["_id"]}, {"$set": {"concept_id": winner_id}}
                )
                moved += 1
        return moved, dropped

    def _invalidate_concept_cache(
        self, cik: str, statement_type: str, concept: str, form_type: str
    ) -> None:
        """Forget any cached concept id for a name that was just promoted away."""
        try:
            self.concept_cache.pop(
                (ConceptKey(cik, statement_type, concept), form_type), None
            )
        except Exception:  # noqa: BLE001 — cache hygiene only
            pass

    def _create_concept(
        self, cik: str, statement_type: str, item: dict, form_type: str = "10-K"
    ) -> ObjectId:
        """
        Create a new concept document with taxonomy-based label and proper hierarchy placement.
        Ensures concepts are fitted into hierarchy correctly and preserves abstract concepts for hierarchy.
        """
        if item.get("concept", "").split(":")[-1].endswith("Abstract"):
            return None
        # custom: grouping headers (e.g. custom:ProductSegmentation) are allowed through
        # with abstract=True — they are NOT structural XBRL noise.
        is_custom_grouping = item.get("concept", "").startswith("custom:")
        if not is_custom_grouping and item.get("abstract"):
            return None
        if not is_custom_grouping:
            item["abstract"] = False

        # The source label, else the concept name (the US-GAAP taxonomy label
        # lookup was never enabled and was deleted: DEAD-7, D-122).
        taxonomy_label = item.get("label", item["concept"])

        # Never persist XBRL presentation tags ("[Member]", "[Text Block]" ...).
        taxonomy_label = clean_label(taxonomy_label) or item["concept"]

        # custom: grouping headers are stored with abstract=True; everything else is False.
        is_abstract = bool(is_custom_grouping and item.get("abstract"))

        # Compute the cross-era canonical concept name so equivalent concepts
        # (e.g. ASC 606 revenue, continuing-operations cash-flow variants) form a
        # single continuous time series for downstream consumers.
        canonical = canonical_concept(item["concept"])

        # Ensure proper hierarchy placement by preserving path and order_key
        concept_doc = ConceptDocument(
            company_cik=cik,
            statement_type=statement_type,
            concept=item["concept"],
            form_type=form_type,  # Add form_type to the document
            label=taxonomy_label,  # Use taxonomy-based label or fallback
            canonical_concept=canonical,  # Cross-era canonical name
            path=item.get("path"),  # Preserve hierarchy path for correct placement
            order_key=item.get(
                "order_key"
            ),  # Preserve order for correct hierarchy position
            abstract=is_abstract,  # True for custom: grouping headers, False for all others
            calculated=bool(item.get("calculated", False)),
            dimension=item.get("dimension", False),
            parent_concept=item.get("parent_concept"),
            parent_path=item.get("parent_path"),
            parent_concept_id=item.get("parent_concept_id"),
        )

        # Get the appropriate concept repository based on form type
        concept_repo = self._get_concept_repo_by_form_type(form_type)

        # Use DuplicatePreventionManager with the specific repository for this form type
        duplicate_manager = DuplicatePreventionManager(self.config, concept_repo)
        if item.get("_line_match") is not None:
            # known to be no stored row, though one may have had this tag before
            return concept_repo.insert_new(concept_doc)
        concept_id = duplicate_manager.safe_insert_concept(concept_doc)

        if concept_id is None:
            # Fallback to finding existing concept
            existing = concept_repo.find_existing(
                cik,
                statement_type,
                item["concept"],
                dimension_concept=item.get("dimension", False),
                parent_concept=(
                    item.get("parent_concept")
                    if item["concept"].startswith("custom:")
                    else None
                ),
            )
            if existing:
                logger.warning(
                    f"Using existing concept for {item['concept']} after failed creation"
                )
                return existing["_id"]
            else:
                raise ValueError(f"Failed to create or find concept {item['concept']}")

        logger.debug(
            f"Successfully created new concept: {item['concept']} with hierarchy path: {item.get('path', 'N/A')}"
        )
        return concept_id
