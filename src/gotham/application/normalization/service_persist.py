"""``FinancialNormalizationService``: persisting a bundle: statement rows, comparative periods, period-date alignment, hierarchy updates (D-144).

Methods moved verbatim from ``service.py``; the service class there combines
this mixin with the others.
"""

from gotham.domain.forms import is_quarterly_form
import re
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Iterator, Optional

from bson import ObjectId

from gotham.application.normalization.service_base import (
    _ALLOWED_STATEMENT_TYPES,
    ServiceMixinBase,
    _is_annual_form_type,
    logger,
)
from gotham.application.xbrl_ingest.cash_flow_lines import add_cash_flow_lines
from gotham.application.normalization.filing_lines import (
    keep_company_lines,
    match_column_lines,
    match_filing_lines,
)
from gotham.application.normalization.merged_lines import (
    empty_merged_lines,
    lines_that_complete,
    note_given,
    second_places,
    section_values,
    turn_restated_signs,
)
from gotham.application.normalization.runtime import runtime
from gotham.application.sec_sources import sec_sources
from gotham.domain.concepts.labels import clean_label, shared_labels
from gotham.domain.concepts.row_identity import is_polluted_path
from gotham.domain.earnings.deaccumulate import quarter_from_ytd, ytd_in_stored_sign
from gotham.domain.statements.derivation import evidence_of, replaced_before
from gotham.domain.statements.models import (
    StatementBundle,
)
from gotham.domain.statements.sign_convention import (
    known_in_stored_sign,
    mark_for_value,
    printed_sign_stands,
)
from gotham.domain.statements.valued_rows import rows_to_write


class PersistMixin(ServiceMixinBase):
    """Mixin of ``FinancialNormalizationService``: persisting a bundle: statement rows, comparative periods, period-date alignment, hierarchy updates."""

    def persist_statement_bundle(
        self,
        bundle: Optional[StatementBundle],
        *,
        enforce_allowed_types: bool = True,
        replace_existing: bool = False,
        allow_new_concepts: bool = True,
        enable_revisions: bool = True,
        only_if_revised: bool = False,
        source_html: Optional[str] = None,
        verifier: Any = None,
    ) -> bool:
        """WRITES: persist an approved bundle to the target database.

        The only in-memory entry point that mutates the database.  Mirrors the
        historical write order exactly: ensure company -> resolve concept paths
        -> create/reuse concepts -> create/reuse dimensional concepts -> write
        values.

        Args:
            bundle: The bundle to persist (``None`` is a no-op).
            enforce_allowed_types: When True (merged pipeline) statements
                outside ``_ALLOWED_STATEMENT_TYPES`` are skipped.  The legacy
                source-DB path passes False to preserve its historical
                behaviour of processing every statement type.
            replace_existing: True for a ``--reload``: an existing row for the
                same period is overwritten instead of skipped, so the reload
                actually replaces the period's values.

        Returns:
            True when the bundle was written, False when it was skipped.
        """
        if bundle is None:
            return False

        if (
            enforce_allowed_types
            and bundle.statement_type not in _ALLOWED_STATEMENT_TYPES
        ):
            if not only_if_revised:
                self._ensure_company_in_target_from_dict(bundle.company_doc)
            logger.debug(
                f"Skipping statement_type='{bundle.statement_type}' (not in allowed set)"
            )
            return False

        sources = sec_sources()
        active_verifier = verifier
        if active_verifier is None:
            try:
                active_verifier = sources.sign_verifier(
                    source_html,
                    cik=bundle.company_cik,
                    accession_number=bundle.accession_number,
                )
            except Exception as exc:  # no usable HTML: keep the XBRL signs
                active_verifier = sources.unavailable_verifier(str(exc))
        self._active_verifier = active_verifier
        sources.verify_statement_bundle(bundle, active_verifier)

        # Recorded (never raised) per-item write defects for THIS call so the
        # caller can surface them without the statement being lost.
        self.last_write_failures: list[dict] = []
        self.last_revisions: list[dict] = []
        self.last_changed_years: set[int] = set()

        # D-171: only rows with a value are written; a grouping header is
        # the one row that may be written without one.
        kept, dropped = rows_to_write(
            list(bundle.concepts or []),
            getattr(bundle, "comparative_periods", None) or [],
        )
        if dropped:
            bundle.concepts = kept
            logger.info(
                "persist: %d row(s) without a value not written: %s",
                len(dropped),
                dropped[:10],
            )

        if only_if_revised:
            allow_new_concepts = False

        # Companies are ensured before the statement-type filter (historical
        # behaviour).  A bundle with an empty company_doc is a safe no-op.
        if not only_if_revised:
            self._ensure_company_in_target_from_dict(bundle.company_doc)

        from gotham.domain.statements.models import (
            Filing as _Filing,
        )
        from gotham.domain.statements.models import (
            FinancialStatement as _FS,
        )

        filing = _Filing(
            id=bundle.filing_id,
            form_type=bundle.form_type,
            accession_number=bundle.accession_number,
            filing_date=getattr(bundle, "filing_date", None),
        )
        statement = _FS(
            id=bundle.statement_id,
            company_cik=bundle.company_cik,
            filing_id=bundle.filing_id,
            statement_type=bundle.statement_type,
            reporting_period=bundle.reporting_period,
            created_at=bundle.created_at,
            financial_data=bundle.source_items,
        )

        logger.debug(
            f"Persisting bundle: {statement.statement_type} for CIK {statement.company_cik}"
        )

        concept_repo = self._get_concept_repo_by_form_type(filing.form_type)
        concept_mapping: dict = {}

        # P5 hierarchy resolution normally runs before this method. Resolved
        # bundles keep their approved company-specific path/order_key. The
        # fallback below preserves the P1/legacy behavior for direct callers
        # that bypass the graph.
        def _promote(item: dict, index: int) -> dict:
            """Resolve an item's hierarchy placement.

            The hierarchy agent owns placement.  A resolved item keeps the
            agent's path/order_key/level.  An UNRESOLVED item is left unplaced
            (path/order_key stay as-is, i.e. None) — the agent's structural
            critic reports unplaced rows so they are fixed before finalize.
            We never invent a path or copy a reference from another company
            here: that silently corrupted the tree (wrong parents, duplicate
            slots, broken parent references).
            """
            promoted_item = item.copy()
            if item.get("_hierarchy_resolved"):
                promoted_item["level"] = item.get(
                    "hierarchy_level", item.get("level", 0)
                )
            return promoted_item

        # Do NOT insert abstract wrapper concepts into the database (matching the reference
        # companies, which have 0 abstract concepts in the DB).
        # Exception: ``custom:`` prefixed grouping headers (e.g. custom:ProductSegmentation)
        # are deliberately abstract rows inserted by the hierarchy agent to group multi-
        # dimensional segment breakdowns.  They must be stored with abstract=True so the
        # agent and UI can distinguish them from financial line items.
        all_concepts_to_persist = [
            item
            for item in (list(bundle.concepts) + list(bundle.abstract_concepts or []))
            if not item.get("concept", "").split(":")[-1].endswith("Abstract")
        ]
        promoted_concepts = [
            _promote(item, i) for i, item in enumerate(all_concepts_to_persist)
        ]
        promoted_ids: list = []
        ambiguous = shared_labels(promoted_concepts)
        # Ids are cached for one filing only: a later one with the same tag must still
        # give the row its newest label and name.
        self.concept_cache.clear()
        # the lines of this filing: a label fallback never lands on one of them (D-208)
        self._bundle_concepts = {
            str(i.get("concept")) for i in promoted_concepts if i.get("concept")
        }
        for item in promoted_concepts:
            label = (clean_label(item.get("label")) or "").lower()
            item["_label_shared"] = label in ambiguous
        # the rows of earlier filings; only a filing with note parts needs them (D-278)
        stored_before: set = set()
        if any(i.get("note_parent") for i in promoted_concepts):
            scope = {
                "cik": statement.company_cik,
                "statement_type": statement.statement_type,
            }
            stored_before.update(concept_repo.collection.distinct("_id", scope))
            stored_before -= self._rows_only_of(
                self._get_value_repo_by_form_type(filing.form_type).collection,
                scope,
                filing.accession_number,
            )
        # D-236: the rows of all lines are decided together, from the figures
        self.last_line_matches = match_filing_lines(
            bundle,
            promoted_concepts,
            concept_repo.collection,
            self._get_value_repo_by_form_type(filing.form_type).collection,
        )
        for item in promoted_concepts:
            item["_line_match"] = self.last_line_matches.get(str(item.get("concept")))
            # Preserve abstract=True for custom: grouping headers; force False for everything else.
            if not item.get("concept", "").startswith("custom:"):
                item["abstract"] = False
            try:
                concept_id = self._get_or_create_concept(
                    statement.company_cik,
                    statement.statement_type,
                    item,
                    filing.form_type,
                    allow_create=allow_new_concepts,
                    accession=filing.accession_number,
                )
            except Exception as exc:  # noqa: BLE001 — one bad row must not lose the statement
                logger.error(
                    "persist: could not place concept %r (%s); skipping its values",
                    item.get("concept"),
                    exc,
                    exc_info=True,
                )
                self.last_write_failures.append(
                    {
                        "concept": item.get("concept"),
                        "stage": "concept",
                        "error": str(exc),
                    }
                )
                concept_id = None
            promoted_ids.append(concept_id)
            if concept_id:
                concept_mapping[item["concept"]] = concept_id

        self.rows_of_statement[
            (str(filing.accession_number or ""), statement.statement_type)
        ] = dict(concept_mapping)

        self._apply_note_parents(promoted_concepts)

        logger.info(
            f"Promotion: promoted {len(promoted_concepts)} concept(s) (abstract wrappers skipped)"
        )

        if allow_new_concepts:
            self._rehome_under_parents(
                concept_repo,
                statement.company_cik,
                statement.statement_type,
                promoted_concepts,
                promoted_ids,
            )
            self._place_new_parts(
                concept_repo,
                statement.company_cik,
                statement.statement_type,
                promoted_concepts,
                promoted_ids,
                stored_before,
            )

        # PHASE 3: Dimensional concepts
        dimensional_concept_mapping: dict = {}
        _placed_dims: set = set()
        # every slice of this bundle: a stored row that already holds one of them is
        # not a rename target for another (D-199)
        self._bundle_slice_signatures = {
            str(d.get("slice_signature") or "")
            for d in bundle.dimensional_concepts
            if d.get("slice_signature")
        }
        for dim in bundle.dimensional_concepts:
            parent_concept_name = dim["parent_concept"]
            parent_concept_id = concept_mapping.get(parent_concept_name)
            if not parent_concept_id and dim.get("container_concept"):
                parent_concept_id = concept_mapping.get(dim["container_concept"])
                parent_concept_name = dim["container_concept"]
            if parent_concept_id:
                try:
                    # Another slice with the same parent and lead member (severance
                    # under a second plan) is a row of its own that takes a default
                    # placement: the hierarchy placed only the first (D-199).
                    _again = (parent_concept_name, dim["concept"]) in _placed_dims
                    _placed_dims.add((parent_concept_name, dim["concept"]))
                    dim_concept_id = self._get_or_create_dimensional_concept(
                        concept_id=parent_concept_id,
                        company_cik=statement.company_cik,
                        statement_type=statement.statement_type,
                        dimension_data=dim["dimension_data"],
                        form_type=filing.form_type,
                        assigned_path=None if _again else dim.get("path"),
                        assigned_order_key=None if _again else dim.get("order_key"),
                        parent_header=dim.get(
                            "parent_header"
                        ),  # NEW: grouping header awareness
                        alias_target=dim.get("_concept_target"),
                        allow_create=allow_new_concepts,
                    )
                    if dim_concept_id:
                        dimensional_concept_mapping.setdefault(
                            (dim["parent_concept"], dim["concept"]), dim_concept_id
                        )
                        if dim.get("container_concept"):
                            dimensional_concept_mapping.setdefault(
                                (dim["container_concept"], dim["concept"]),
                                dim_concept_id,
                            )
                except Exception as e:
                    logger.warning(
                        f"Error creating dimensional concept {dim['concept']}: {e}"
                    )

        # PHASE 4: Values
        for item in promoted_concepts:
            if item.get("abstract", False):
                continue
            concept_id = concept_mapping.get(item["concept"])
            if not concept_id:
                if allow_new_concepts:
                    logger.warning(f"Concept ID not found for: {item['concept']}")
                continue
            time_period_values = self._extract_time_period_values(item)
            for _, value in time_period_values.items():
                if value is not None:
                    try:
                        self._create_value_record(
                            concept_id=concept_id,
                            statement=statement,
                            filing=filing,
                            item=item,
                            value=value,
                            is_calculated=bool(item.get("calculated", False)),
                            replace_existing=replace_existing,
                            only_if_revised=only_if_revised,
                        )
                    except Exception as exc:  # noqa: BLE001 — skip the value, keep the row
                        logger.error(
                            "persist: value write failed for %r: %s",
                            item.get("concept"),
                            exc,
                            exc_info=True,
                        )
                        self.last_write_failures.append(
                            {
                                "concept": item.get("concept"),
                                "stage": "value",
                                "error": str(exc),
                            }
                        )
            if "dimensional_facts" in item:
                try:
                    self._process_dimensional_data_enhanced(
                        concept_id=concept_id,
                        statement=statement,
                        filing=filing,
                        item=item,
                        dimensional_concept_mapping=dimensional_concept_mapping,
                        replace_existing=replace_existing,
                        allow_new_concepts=allow_new_concepts,
                        concept_mapping=concept_mapping,
                        only_if_revised=only_if_revised,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "persist: dimensional value write failed for %r: %s",
                        item.get("concept"),
                        exc,
                        exc_info=True,
                    )
                    self.last_write_failures.append(
                        {
                            "concept": item.get("concept"),
                            "stage": "dimensional",
                            "error": str(exc),
                        }
                    )

        if self.last_write_failures:
            logger.error(
                "persist: %s %s wrote with %d non-fatal item defect(s): %s",
                statement.company_cik,
                statement.statement_type,
                len(self.last_write_failures),
                [f["concept"] for f in self.last_write_failures][:10],
            )

        # PHASE 5: Comparative prior-period revisions (enabled by default)
        if enable_revisions and getattr(bundle, "comparative_periods", None):
            try:
                self._persist_comparative_period_slices(
                    bundle=bundle,
                    filing=filing,
                    statement=statement,
                    concept_mapping=concept_mapping,
                    dimensional_concept_mapping=dimensional_concept_mapping,
                    allow_new_concepts=allow_new_concepts,
                    only_if_revised=only_if_revised,
                )
            except Exception as exc:  # noqa: BLE001 — comparative defect never fails primary statement
                logger.warning(
                    "persist: comparative revision pass failed for %s %s: %s",
                    statement.company_cik,
                    statement.statement_type,
                    exc,
                    exc_info=True,
                )

        # Align dates and accession numbers across the fiscal period so older/divergent rows in the DB
        # (e.g. from 8-K or 6-K earnings releases with off-by-one dates or separate accession numbers)
        # do not produce split columns and use a unified canonical accession number.
        rp = statement.reporting_period or {}
        fy = rp.get("fiscal_year")
        pd = rp.get("period_date")
        ed = rp.get("end_date")
        q = rp.get("quarter") if not _is_annual_form_type(filing.form_type) else None
        if not only_if_revised and fy and pd:
            self._align_period_dates_for_fiscal_period(
                company_cik=statement.company_cik,
                fiscal_year=fy,
                quarter=q,
                canonical_period_date=pd,
                canonical_end_date=ed,
                form_type=filing.form_type,
                canonical_accession_number=filing.accession_number,
            )

        # D-211: a fiscal year's opening cash is derived from its stored
        # closing balance and change in cash, for the year and its comparatives
        if (
            not only_if_revised
            and fy
            and statement.statement_type == "cashflow"
            and _is_annual_form_type(filing.form_type)
        ):
            concept_repo = self._get_concept_repo_by_form_type(filing.form_type)
            for year in (fy, fy - 1, fy - 2):
                try:
                    add_cash_flow_lines(
                        self.annual_value_repo.collection,
                        concept_repo.collection,
                        statement.company_cik,
                        year,
                        None,
                    )
                except Exception as exc:  # noqa: BLE001 — a derived line never fails the statement
                    logger.warning(
                        "persist: beginning cash for %s FY%s not derived: %s",
                        statement.company_cik,
                        year,
                        exc,
                    )

        if not only_if_revised:
            lines_repo = None
            try:
                lines_repo = runtime().company_lines(self.db_connection.target_db)
                keep_company_lines(
                    lines_repo,
                    statement.company_cik,
                    statement.statement_type,
                    "annual" if _is_annual_form_type(filing.form_type) else "quarterly",
                    str(pd)[:10] if pd else None,
                )
            except Exception as exc:  # noqa: BLE001 — the rows are written; the next load gives the ids
                logger.error(
                    "persist: no line ids for %s %s: %s",
                    statement.company_cik,
                    statement.statement_type,
                    exc,
                    exc_info=True,
                )
                self.last_write_failures.append(
                    {"concept": None, "stage": "line_id", "error": str(exc)}
                )
            if lines_repo is not None:
                try:
                    from gotham.application.normalization.metric_keys import (
                        give_metric_keys,
                    )

                    give_metric_keys(lines_repo, statement.company_cik, allow_llm=False)
                except Exception as exc:  # noqa: BLE001 — best-effort per filing; company stage retries
                    logger.warning(
                        "persist: metric keys not updated for %s: %s",
                        statement.company_cik,
                        exc,
                    )

        self._active_verifier = None
        return True

    @staticmethod
    def _apply_note_parents(items: list) -> None:
        """A proven part of a line that the hierarchy left at the top level belongs to
        that line; a parent the hierarchy named stands (D-220)."""
        for item in items:
            if item.get("note_parent") and not item.get("parent_concept"):
                item["parent_concept"] = item["note_parent"]

    @staticmethod
    def _rehome_under_parents(
        concept_repo: Any,
        cik: str,
        statement_type: str,
        items: list,
        ids: list,
    ) -> None:
        """Keep a new row's path under the stored path of its parent row (D-205).

        The hierarchy agent numbers a new row inside its own tree; the parent it
        names may be stored at another path (written by an earlier filing). The
        agent's choice of parent stands; the row, with the rows of this statement
        below it, moves to the next free slot under the parent's stored path.
        Only a row that took the agent's path is moved, never one kept as stored.
        """
        col = concept_repo.collection
        scope = {"cik": cik, "statement_type": statement_type}
        mine = {i for i in ids if i}
        order = sorted(
            (
                (item, cid)
                for item, cid in zip(items, ids, strict=True)
                if cid and item.get("path") and item.get("parent_concept")
            ),
            key=lambda pair: len(str(pair[0]["path"]).split(".")),
        )
        for item, cid in order:
            row = col.find_one({"_id": cid}, {"path": 1})
            old = (row or {}).get("path")
            if not old or old != item.get("path") or is_polluted_path(old):
                continue
            parent = col.find_one(
                {
                    **scope,
                    "concept": item["parent_concept"],
                    "dimension_concept": {"$ne": True},
                },
                {"path": 1},
            )
            base = (parent or {}).get("path")
            if not base or is_polluted_path(base) or old.startswith(base + "."):
                continue
            used = col.distinct(
                "path",
                {**scope, "path": {"$regex": "^" + re.escape(base) + r"\.\d+$"}},
            )
            last = max((int(p.rsplit(".", 1)[1]) for p in used), default=0)
            new = f"{base}.{last + 1:03d}"
            for doc in col.find(
                {
                    "_id": {"$in": list(mine)},
                    "path": {"$regex": "^" + re.escape(old) + r"(\.|$)"},
                },
                {"path": 1},
            ):
                moved = new + doc["path"][len(old) :]
                depth = len(moved.split(".")) - 1
                col.update_one(
                    {"_id": doc["_id"]},
                    {"$set": {"path": moved, "hierarchy_level": depth, "level": depth}},
                )
            for other, ocid in zip(items, ids, strict=True):
                if (
                    ocid
                    and other.get("path")
                    and str(other["path"]).startswith(old + ".")
                ):
                    other["path"] = new + str(other["path"])[len(old) :]
            item["path"] = new

    @staticmethod
    def _rows_only_of(values: Any, scope: dict, accession: Optional[str]) -> set:
        """The rows whose figures all come from this filing: it is read again, and its
        rows are placed as on the first read (D-278)."""
        if not accession:
            return set()
        other = {"$nin": [accession, None]}
        ours = values.distinct("concept_id", {**scope, "accession_number": accession})
        others = values.distinct(
            "concept_id",
            {
                **scope,
                "$or": [
                    {"accession_number": other},
                    {"revisions": {"$elemMatch": {"accession_number": other}}},
                ],
            },
        )
        return set(ours) - set(others)

    @staticmethod
    def _place_new_parts(
        concept_repo: Any,
        cik: str,
        statement_type: str,
        items: list,
        ids: list,
        stored_before: set,
    ) -> None:
        """A new row that is a proven part of a line stands under that line (D-278).

        The sum in the note is proof; the hierarchy step can take the line for another
        one that had its tag before. A grouping header in between stands, and so does
        every row stored by an earlier filing.
        """
        col = concept_repo.collection
        scope = {"cik": cik, "statement_type": statement_type}
        ids_by_tag = {
            str(i.get("concept")): c for i, c in zip(items, ids, strict=True) if c
        }
        part_of = {
            str(i.get("concept")): str(i["note_parent"])
            for i in items
            if i.get("note_parent")
        }

        def depth(tag: str) -> int:
            seen: set[str] = set()
            while tag in part_of and tag not in seen:
                seen.add(tag)
                tag = part_of[tag]
            return len(seen)

        for tag in sorted(part_of, key=depth):  # a line before its own parts
            row_id, line_id = ids_by_tag.get(tag), ids_by_tag.get(part_of[tag])
            if not row_id or not line_id or row_id in stored_before:
                continue
            if row_id == line_id:
                continue
            paths = {
                str(d["path"]): d
                for d in col.find(
                    {**scope, "dimension_concept": {"$ne": True}},
                    {"path": 1, "concept": 1},
                )
                if d.get("path")
            }
            own = {d["_id"]: p for p, d in paths.items()}
            old, base = own.get(row_id), own.get(line_id)
            if not old or not base or is_polluted_path(old) or is_polluted_path(base):
                continue
            above = old.rpartition(".")[0]
            while above and str(paths.get(above, {}).get("concept")).startswith(
                "custom:"
            ):
                above = above.rpartition(".")[0]
            if above == base or base.startswith(old + "."):
                continue
            used = col.distinct(
                "path", {**scope, "path": {"$regex": f"^{re.escape(base)}\\.\\d+$"}}
            )
            last = max((int(p.rsplit(".", 1)[1]) for p in used), default=0)
            new = f"{base}.{last + 1:03d}"
            for doc in list(
                col.find(
                    {**scope, "path": {"$regex": f"^{re.escape(old)}(\\.|$)"}},
                    {"path": 1},
                )
            ):
                moved = new + doc["path"][len(old) :]
                level = moved.count(".")
                col.update_one(
                    {"_id": doc["_id"]},
                    {"$set": {"path": moved, "hierarchy_level": level, "level": level}},
                )
            for other in items:
                path = str(other.get("path") or "")
                if ids_by_tag.get(str(other.get("concept"))) == row_id:
                    other["path"], other["parent_concept"] = new, part_of[tag]
                elif path.startswith(old + "."):
                    other["path"] = new + path[len(old) :]

    def _persist_comparative_period_slices(
        self,
        *,
        bundle: StatementBundle,
        filing: Any,
        statement: Any,
        concept_mapping: Dict[str, ObjectId],
        dimensional_concept_mapping: Dict[tuple, ObjectId],
        allow_new_concepts: bool = True,
        only_if_revised: bool = False,
    ) -> None:
        """Persist comparative prior-period facts against stored periods to capture revisions."""
        from gotham.domain.statements.models import FinancialStatement as _FS

        same_cadence_annual = _is_annual_form_type(filing.form_type)

        for sl in getattr(bundle, "comparative_periods", None) or []:
            target_ft = sl.get("target_form_type") or filing.form_type
            p_kind = sl.get("period_kind") or ""
            comp_rp = dict(sl.get("reporting_period") or {})
            comp_fy = comp_rp.get("fiscal_year")
            comp_q = comp_rp.get("quarter")
            if not comp_fy:
                continue

            target_is_annual = _is_annual_form_type(target_ft)
            value_repo = self._get_value_repo_by_form_type(target_ft)
            concept_repo = self._get_concept_repo_by_form_type(target_ft)

            # Only apply comparative updates to historical periods that have already been loaded
            # in the database (prevents single-period --fiscal-year runs from creating unloaded years).
            period_probe: Dict[str, Any] = {
                "cik": statement.company_cik,
                "statement_type": statement.statement_type,
                "reporting_period.fiscal_year": comp_fy,
            }
            if not target_is_annual and comp_q is not None:
                period_probe["reporting_period.quarter"] = comp_q
            if value_repo.collection.find_one(period_probe, {"_id": 1}) is None:
                continue

            comp_stmt = _FS(
                id=statement.id,
                company_cik=statement.company_cik,
                filing_id=filing.id,
                statement_type=statement.statement_type,
                reporting_period=comp_rp,
                created_at=statement.created_at,
                financial_data=[],
            )

            ambiguous_here = shared_labels(sl.get("concepts") or [])
            same_rows = target_is_annual == same_cadence_annual
            names = {str(c.get("concept")) for c in sl.get("concepts") or []}
            column_rows: Dict[str, Any] = {}
            if not same_rows or names - set(concept_mapping):
                column_rows = match_column_lines(
                    statement,
                    filing.accession_number,
                    sl,
                    target_ft,
                    concept_repo.collection,
                    value_repo.collection,
                    {} if same_rows else self._line_ids_of(filing, concept_mapping),
                )
            taken = set(column_rows.values()) | (
                {concept_mapping[n] for n in names if n in concept_mapping}
                if same_rows
                else set()
            )

            before = section_values(
                concept_repo.collection,
                value_repo.collection,
                comp_stmt,
                None if target_is_annual else comp_q,
            )

            places = second_places(concept_repo.collection, before)

            def _resolve_target_cid(
                c_name: str, lbl: Optional[str] = None
            ) -> Optional[ObjectId]:
                cid = _row_of(c_name, lbl)
                return places.get(cid, cid)

            def _row_of(c_name: str, lbl: Optional[str] = None) -> Optional[ObjectId]:
                if same_rows and c_name in concept_mapping:
                    return concept_mapping[c_name]
                if c_name in column_rows:
                    return column_rows[c_name]
                existing = concept_repo.find_existing(
                    statement.company_cik,
                    statement.statement_type,
                    c_name,
                    dimension_concept=False,
                    label=None
                    if (clean_label(lbl) or "").lower() in ambiguous_here
                    else lbl,
                )
                # a row that is another line of this column is never this one's too
                if existing and (c_name not in names or existing["_id"] not in taken):
                    return existing["_id"]
                return None

            comp_q_ = None if target_is_annual else comp_q
            #: {row: figure} this filing gives for this period
            column: Dict[Any, float] = {}

            def _one_figure(name: Any) -> Any:
                """One figure that cannot be written never costs the others (D-258)."""
                return self._figure_guard(statement, name)

            def _empty_merged_lines() -> None:
                """D-255: a line this filing folded into another keeps no figure."""
                turned = turn_restated_signs(
                    concept_repo.collection,
                    value_repo.collection,
                    comp_stmt,
                    None if target_is_annual else comp_q,
                    column,
                    filing,
                )
                shown = taken | (set(concept_mapping.values()) if same_rows else set())
                emptied = empty_merged_lines(
                    concept_repo.collection,
                    value_repo.collection,
                    comp_stmt,
                    None if target_is_annual else comp_q,
                    before,
                    shown,
                    filing,
                    column,
                )
                if emptied or turned:
                    self._note_changed_year(comp_rp)

            if (
                p_kind in ("ytd_6m", "ytd_9m")
                and statement.statement_type == "cashflow"
                and comp_q in (2, 3)
            ):
                prior_qs = [1] if comp_q == 2 else [1, 2]
                #: lines the quarters before do not have, with their figure if they had none
                without_priors: Dict[Any, tuple[dict, float]] = {}
                for c_item in sl.get("concepts") or []:
                    cid = _resolve_target_cid(c_item["concept"], c_item.get("label"))
                    if not cid:
                        continue
                    prior_docs = list(
                        value_repo.collection.find(
                            {
                                "cik": statement.company_cik,
                                "concept_id": cid,
                                "reporting_period.fiscal_year": comp_fy,
                                "reporting_period.quarter": {"$in": prior_qs},
                                "dimension_value": {"$ne": True},
                            }
                        )
                    )
                    by_q = {
                        (d.get("reporting_period") or {}).get("quarter"): float(
                            d["value"] or 0.0
                        )
                        for d in prior_docs
                        # a quarter whose figure moved to another line has none (D-298)
                        if isinstance(d.get("value"), (int, float))
                        or d.get("merged_away")
                    }
                    marks = c_item.get("sign_info") or {}
                    if marks.get("instant"):
                        continue  # a balance is not a sum of quarters
                    ytd = float(c_item["value"])
                    if not all(pq in by_q for pq in prior_qs):
                        without_priors[cid] = (c_item, ytd - sum(by_q.values()))
                        continue
                    priors = [
                        *(by_q[pq] for pq in prior_qs),
                        *(replaced_before(evidence_of(d)) for d in prior_docs),
                    ]
                    target = value_repo.collection.find_one(
                        {
                            "cik": statement.company_cik,
                            "concept_id": cid,
                            "reporting_period.fiscal_year": comp_fy,
                            "reporting_period.quarter": comp_q,
                            "dimension_value": {"$ne": True},
                        }
                    )
                    own = (target or {}).get("as_reported") or target or {}
                    if isinstance(
                        own.get("value"), (int, float)
                    ) and not printed_sign_stands("cashflow", c_item):
                        printed = ytd
                        ytd = ytd_in_stored_sign(
                            ytd,
                            priors,
                            float(own["value"]),
                            known_in_stored_sign(prior_docs, c_item, ytd),
                        )
                        # the mark says when the figure was turned
                        c_item = {
                            **c_item,
                            **{
                                name: mark_for_value(c_item[name], printed, ytd)
                                for name in ("sec_html_sign", "sign_info")
                                if c_item.get(name)
                            },
                        }
                    standalone_val = quarter_from_ytd(ytd, priors, ndigits=6)
                    column[cid] = standalone_val
                    with _one_figure(c_item["concept"]):
                        self._create_value_record(
                            concept_id=cid,
                            statement=comp_stmt,
                            filing=filing,
                            item=c_item,
                            value=standalone_val,
                            is_calculated=True,
                            is_comparative=True,
                            only_if_revised=only_if_revised,
                            in_stored_convention=True,
                            target_form_override=target_ft,
                        )
                _empty_merged_lines()
                for cid in lines_that_complete(
                    concept_repo.collection,
                    value_repo.collection,
                    comp_stmt,
                    comp_q,
                    {cid: value for cid, (_, value) in without_priors.items()},
                ):
                    c_item, standalone_val = without_priors[cid]
                    with _one_figure(c_item["concept"]):
                        self._create_value_record(
                            concept_id=cid,
                            statement=comp_stmt,
                            filing=filing,
                            item=c_item,
                            value=standalone_val,
                            is_calculated=True,
                            is_comparative=True,
                            only_if_revised=True,
                            fill_missing=True,
                            target_form_override=target_ft,
                        )
                continue

            if p_kind not in ("annual", "quarterly"):
                continue

            for c_item in sl.get("concepts") or []:
                cid = _resolve_target_cid(c_item["concept"], c_item.get("label"))
                if not cid:
                    continue
                column[cid] = float(c_item["value"])
                with _one_figure(c_item["concept"]):
                    self._create_value_record(
                        concept_id=cid,
                        statement=comp_stmt,
                        filing=filing,
                        item=c_item,
                        value=float(c_item["value"]),
                        # a three-month cash flow column is a quarter already: it must
                        # not be read as year to date and subtracted from (D-219)
                        is_calculated=bool(c_item.get("calculated", False))
                        or (
                            p_kind == "quarterly"
                            and statement.statement_type == "cashflow"
                            and not (
                                c_item.get("sec_html_sign")
                                or c_item.get("sign_info")
                                or {}
                            ).get("instant")
                        ),
                        is_comparative=True,
                        only_if_revised=True,
                        fill_missing=True,  # also in --fill-revised runs (D-230)
                        target_form_override=target_ft,
                    )

            for df_entry in sl.get("dimensional_facts") or []:
                p_concept = df_entry.get("parent_concept")
                dim_data = df_entry.get("dimension_data") or {}
                if not p_concept or dim_data.get("value") is None:
                    continue
                seg_type, dim_concept = self._determine_segment_info(dim_data)
                if seg_type == "unknown" and dim_concept == "unknown":
                    continue
                dim_cid = None
                if target_is_annual == same_cadence_annual:
                    dim_cid = dimensional_concept_mapping.get((p_concept, dim_concept))
                if not dim_cid:
                    p_cid = _resolve_target_cid(p_concept)
                    if p_cid:
                        dim_cid = self._get_or_create_dimensional_concept(
                            concept_id=p_cid,
                            company_cik=statement.company_cik,
                            statement_type=statement.statement_type,
                            dimension_data=dim_data,
                            form_type=target_ft,
                            allow_create=False,
                        )
                if not dim_cid:
                    continue
                with _one_figure(p_concept):
                    self._create_dimensional_value_record(
                        dimensional_concept_id=dim_cid,
                        statement=comp_stmt,
                        filing=filing,
                        dimension_data=dim_data,
                        is_comparative=True,
                        only_if_revised=True,
                        fill_missing=True,  # also in --fill-revised runs (D-230)
                        target_form_override=target_ft,
                    )

            note_given(value_repo.collection, comp_stmt, comp_q_, column, filing)
            _empty_merged_lines()

    @contextmanager
    def _figure_guard(self, statement: Any, name: Any) -> Iterator[None]:
        try:
            yield
        except Exception as exc:  # noqa: BLE001 - reported with the statement's defects
            logger.error(
                "persist: earlier-period value not written for %s %s %r: %s",
                statement.company_cik,
                statement.statement_type,
                name,
                exc,
                exc_info=True,
            )
            self.last_write_failures.append(
                {"concept": name, "stage": "comparative", "error": str(exc)}
            )

    def _line_ids_of(
        self, filing: Any, concept_mapping: Dict[str, ObjectId]
    ) -> Dict[str, str]:
        """``{tag: line_id}`` of the rows this filing was written to."""
        rows = self._get_concept_repo_by_form_type(filing.form_type).collection.find(
            {"_id": {"$in": list(concept_mapping.values())}}, {"line_id": 1}
        )
        lines = {r["_id"]: str(r["line_id"]) for r in rows if r.get("line_id")}
        return {c: lines[i] for c, i in concept_mapping.items() if i in lines}

    def _align_period_dates_for_fiscal_period(
        self,
        company_cik: str,
        fiscal_year: int,
        quarter: Optional[int],
        canonical_period_date: str,
        canonical_end_date: Any,
        form_type: str = "10-Q",
        canonical_accession_number: Optional[str] = None,
    ) -> None:
        """Align all existing records for this fiscal period to the canonical filing period date and accession number.

        When a filing is processed, its period_date, end_date, and accession_number are canonical. Any pre-existing
        records for the same company and fiscal period (e.g. from 8-K or 6-K earnings releases with slightly
        different dates or accession numbers) must be aligned to the canonical period date, end date, and accession
        number so that duplicate/split period columns do not appear and a single unified accession number is used
        for the complete column.
        """
        value_repo = self._get_value_repo_by_form_type(form_type)
        query: Dict[str, Any] = {
            "cik": company_cik,
            "reporting_period.fiscal_year": fiscal_year,
            "is_revised": {"$ne": True},
        }
        if quarter is not None:
            query["reporting_period.quarter"] = quarter

        or_conditions: list[Dict[str, Any]] = [
            {"reporting_period.period_date": {"$ne": canonical_period_date}},
            {"dimensional_concept_id": {"$exists": True}},
        ]
        if canonical_end_date:
            or_conditions.append(
                {"reporting_period.end_date": {"$ne": canonical_end_date}}
            )
        if canonical_accession_number:
            or_conditions.append(
                {"accession_number": {"$ne": canonical_accession_number}}
            )
            or_conditions.append(
                {
                    "reporting_period.accession_number": {
                        "$exists": True,
                        "$ne": canonical_accession_number,
                    }
                }
            )

        query["$or"] = or_conditions

        update_set: Dict[str, Any] = {
            "reporting_period.period_date": canonical_period_date,
        }
        if canonical_end_date:
            update_set["reporting_period.end_date"] = canonical_end_date
        if canonical_accession_number:
            update_set["accession_number"] = canonical_accession_number

        try:
            res = value_repo.collection.update_many(
                query,
                {
                    "$set": update_set,
                    "$unset": {
                        "reporting_period.start_date": "",
                        "dimensional_concept_id": "",
                    },
                },
            )
            if res.modified_count > 0:
                logger.info(
                    "Aligned %d existing record(s) for %s FY%s Q%s to canonical period date %s, accession %s",
                    res.modified_count,
                    company_cik,
                    fiscal_year,
                    quarter,
                    canonical_period_date,
                    canonical_accession_number,
                )
        except Exception as exc:
            logger.warning(
                "Failed to align period dates/accession for %s FY%s Q%s: %s",
                company_cik,
                fiscal_year,
                quarter,
                exc,
            )

    def _process_financial_statement_with_filing(self, statement, filing) -> None:
        """Legacy source-DB path: build a bundle from model objects, then persist.

        Preserves the historical behaviour of processing every statement type
        (no allowed-type filter) and not touching the company doc here (the
        caller ensures the company before processing).
        """
        bundle = self._build_bundle(statement, filing, None)
        self.persist_statement_bundle(bundle, enforce_allowed_types=False)

    def apply_hierarchy_updates(self, updates: list[dict]) -> None:
        """Apply agent-approved repairs to existing concept hierarchy metadata.

        The hierarchy agent owns these fields (path/order_key/parent/level) via
        its tool calls; this is a dumb writer that persists exactly what the
        agent finalized. A row that moves takes the rows below it along, except
        the ones the agent placed itself (D-206): a stored member keeps hanging
        under its line instead of staying at the line's old path.
        """
        placed = {u.get("_id") for u in updates or [] if u.get("_id")}
        moves: list[tuple[Any, dict, str]] = []
        for update in updates or []:
            concept_id = update.get("_id")
            new_path = update.get("path")
            if not concept_id or not new_path or is_polluted_path(new_path):
                continue
            for repo in (self.quarterly_concept_repo, self.annual_concept_repo):
                row = repo.collection.find_one(
                    {"_id": concept_id}, {"path": 1, "cik": 1, "statement_type": 1}
                )
                if row:
                    old = row.get("path")
                    if old and old != new_path and not is_polluted_path(old):
                        moves.append((repo, row, str(new_path)))
                    break
        for update in updates or []:
            concept_id = update.get("_id")
            if not concept_id:
                continue
            repo = self._get_concept_repo_by_form_type(
                "10-Q" if is_quarterly_form(update.get("form_type")) else "10-K"
            )
            fields = {
                key: update[key]
                for key in (
                    "path",
                    "order_key",
                    "hide",
                    "abstract",
                    "hierarchy_level",
                    "level",
                )
                if update.get(key) is not None
            }
            if fields:
                # User rule: don't hide any concept, instead put in path 555
                if fields.get("path") == "555":
                    fields["hide"] = False
                fields["hierarchy_repaired_at"] = datetime.utcnow()
                fields["hierarchy_repair_reason"] = update.get("reason", "agent_repath")
                res = repo.collection.update_one({"_id": concept_id}, {"$set": fields})
                if res.matched_count == 0:
                    other_repo = (
                        self.annual_concept_repo
                        if repo == self.quarterly_concept_repo
                        else self.quarterly_concept_repo
                    )
                    other_repo.collection.update_one(
                        {"_id": concept_id}, {"$set": fields}
                    )
        for repo, row, new_path in sorted(
            moves, key=lambda m: len(str(m[1]["path"]).split("."))
        ):
            old = str(row["path"])
            for doc in repo.collection.find(
                {
                    "cik": row.get("cik"),
                    "statement_type": row.get("statement_type"),
                    "path": {"$regex": "^" + re.escape(old + ".")},
                    "_id": {"$nin": list(placed)},
                },
                {"path": 1},
            ):
                moved = new_path + str(doc["path"])[len(old) :]
                depth = len(moved.split(".")) - 1
                repo.collection.update_one(
                    {"_id": doc["_id"]},
                    {"$set": {"path": moved, "hierarchy_level": depth, "level": depth}},
                )

    def update_hierarchy_seed_metadata(self, cik: str, hierarchy_plan: dict) -> None:
        """Persist P5 hierarchy seed metadata after financial data writes."""
        if not cik or not hierarchy_plan:
            return
        seeded_types = hierarchy_plan.get("seeded_statement_types") or []
        now = datetime.utcnow()
        update = {
            "hierarchy_seed_version": 1,
            "hierarchy_last_updated_at": now,
        }
        if seeded_types:
            update["hierarchy_seeded_at"] = now
            self.company_repo.target_collection.update_one(
                {"cik": str(cik)},
                {
                    "$set": update,
                    "$addToSet": {
                        "hierarchy_seeded_statement_types": {"$each": seeded_types}
                    },
                },
                upsert=False,
            )
        else:
            self.company_repo.target_collection.update_one(
                {"cik": str(cik)},
                {"$set": update},
                upsert=False,
            )

    def _ensure_company_in_target_from_dict(self, company_doc: dict) -> None:
        """Write company to target DB from an in-memory dict (no source DB read)."""
        cik = company_doc.get("cik")
        if not cik:
            return
        try:
            existing = self.company_repo.find_by_cik_target(cik)
            if existing:
                return
            from gotham.domain.statements.models import Company as _Company

            company = _Company.from_dict(company_doc)
            self.company_repo.insert_target(company)
            logger.info(f"Inserted company {cik} into target DB")
        except Exception as e:
            logger.error(f"Failed to insert company {cik}: {e}", exc_info=True)
