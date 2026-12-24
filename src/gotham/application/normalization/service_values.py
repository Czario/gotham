"""``FinancialNormalizationService``: writing value documents (statement and dimensional) (D-144).

Methods moved verbatim from ``service.py``; the service class there combines
this mixin with the others.
"""

from datetime import datetime
from typing import Any, Dict, Optional

from bson import ObjectId

from gotham.application.normalization.runtime import runtime
from gotham.application.normalization.service_base import (
    ServiceMixinBase,
    _is_annual_form_type,
    logger,
)
from gotham.domain.earnings.deaccumulate import quarter_from_ytd
from gotham.domain.periods.fiscal import cumulative_cashflow_quarter
from gotham.domain.statements.derivation import NOT_REPORTED, derivation, evidence_of
from gotham.domain.statements.sign_convention import (
    as_printed,
    in_stored_sign,
    mark_for_value,
    printed_sign_stands,
)
from gotham.domain.concepts.labels import clean_label
from gotham.domain.concepts.row_identity import (
    is_polluted_path,
    parent_path_of,
)
from gotham.domain.statements.models import (
    ValueDocument,
)
from gotham.domain.statements.reported import reported_fields, reported_name


def _mark_of(item: Dict[str, Any]) -> Dict[str, Any]:
    """How the filing shows a figure's sign: a page without inline XBRL has only
    ``sign_info`` (D-258)."""
    for name in ("sec_html_sign", "sign_info"):
        if item.get(name):
            return {"sec_html_sign": None, "sign_info": None, name: item[name]}
    return {}


def _names_of(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """The tag and label a figure was first reported under, when they are known."""
    names = ("reported_concept", "reported_label")
    return {name: snapshot[name] for name in names if snapshot.get(name)}


class ValueWriteMixin(ServiceMixinBase):
    """Mixin of ``FinancialNormalizationService``: writing value documents (statement and dimensional)."""

    def _create_value_record(
        self,
        concept_id: ObjectId,
        statement,
        filing,
        item: dict,
        value: float,
        is_calculated: bool = False,
        replace_existing: bool = False,
        *,
        is_comparative: bool = False,
        only_if_revised: bool = False,
        fill_missing: bool = False,
        in_stored_convention: bool = False,
        target_form_override: Optional[str] = None,
    ) -> Optional[ObjectId]:
        """
        Create or revision-merge a value record for a specific time period.
        Preserves immutable ``as_reported`` provenance and chronological ``revisions[]``
        while keeping ``value`` at the latest authoritative (revised) figure.

        ``in_stored_convention``: ``value`` was computed from stored quarters, so it
        already has the stored sign convention.
        """
        if (
            not is_comparative
            and not (item.get("sec_html_sign") or item.get("sign_info") or {}).get(
                "instant"
            )
            and cumulative_cashflow_quarter(
                statement.statement_type, filing.form_type, statement.reporting_period
            )
        ):
            return None  # year-to-date: the quarterly step stores the quarter
        from gotham.application.normalization.revisions.revision_tracker import (
            merge_value_observation,
        )

        effective_repo_form = target_form_override or filing.form_type
        # Extract period information from the item
        period_info = self._extract_period_info_from_item(item)

        # Clean reporting_period — keep only canonical fields
        _ALLOWED_RP_KEYS = {"end_date", "period_date", "fiscal_year", "quarter"}
        clean_reporting_period = {
            k: v
            for k, v in (statement.reporting_period or {}).items()
            if k in _ALLOWED_RP_KEYS
        }
        # Annual values are keyed by fiscal year, without a quarter.
        if _is_annual_form_type(effective_repo_form):
            clean_reporting_period.pop("quarter", None)

        # Never insert values for polluted 404/555 concepts (mirrors earning_agent)
        concept_path = item.get("path")
        if not concept_path:
            concept_repo = self._get_concept_repo_by_form_type(effective_repo_form)
            finder = getattr(concept_repo, "find_by_id", None)
            concept_doc = finder(concept_id) if callable(finder) else None
            concept_path = (concept_doc or {}).get("path")
        if is_polluted_path(concept_path):
            logger.info(
                "Skipping value record for concept %s with polluted path %s",
                concept_id,
                concept_path,
            )
            return None

        # Get the appropriate value repository based on form type
        value_repo = self._get_value_repo_by_form_type(effective_repo_form)

        existing_value = value_repo.find_existing_value(
            concept_id,
            clean_reporting_period,
            dimension_value=False,
            company_cik=statement.company_cik,
        )

        if existing_value:
            existing_value = self._hydrate_existing_filing_dates(existing_value)
            existing_value = self._mark_stored_balance(value_repo, existing_value, item)
            was_aligned = False
            if not is_comparative:  # D-218: compare printed with printed
                printed_value = as_printed(existing_value)
                was_aligned = printed_value != existing_value
                existing_value = printed_value
            existing_val = existing_value.get("value")
            merged_on = (existing_value.get("merged_away") or {}).get("filing_date")
            if (
                existing_val is None
                and merged_on
                and str(getattr(filing, "filing_date", None) or "9")[:10]
                < str(merged_on)[:10]
            ):
                return existing_value.get("_id")  # an older filing read again (D-288)

            # Upgrade 2: If an incoming verified value differs from a legacy unverified
            # DB row (missing sec_html_sign), check the original filing's HTML. If the
            # original filing actually reported the incoming value, heal the stale row
            # as XBRL_MAPPING_DIFFERENCE instead of recording a fake revision.
            stale_heal = self._is_legacy_stale_extraction(
                statement.company_cik,
                existing_value,
                value,
                filing.accession_number,
                item,
            )
            if stale_heal is not None:
                orig_as_rep = (
                    dict(existing_value["as_reported"])
                    if isinstance(existing_value.get("as_reported"), dict)
                    else {
                        "value": value,
                        "accession_number": existing_value.get("accession_number"),
                        "form_type": existing_value.get("form_type"),
                        "filing_date": existing_value.get("filing_date"),
                    }
                )
                orig_as_rep["value"] = value
                healed_fields: Dict[str, Any] = {
                    "value": value,
                    "as_reported": orig_as_rep,
                    "is_revised": False,
                    "revisions": [orig_as_rep],
                    "legacy_correction": stale_heal,
                    **_mark_of(item),
                    "corrected_from": existing_val,
                    "corrected_at": datetime.utcnow(),
                }
                healed_fields.update(_names_of(orig_as_rep))
                if existing_value.get("filing_date"):
                    healed_fields["filing_date"] = existing_value["filing_date"]
                value_repo.collection.update_one(
                    {"_id": existing_value["_id"]},
                    {"$set": healed_fields, "$unset": {"revised_info": ""}},
                )
                logger.info(
                    "Healed stale legacy DB value for %s: %s -> %s (verified against original %s; XBRL_MAPPING_DIFFERENCE)",
                    item.get("concept") or concept_id,
                    existing_val,
                    value,
                    stale_heal.get("verified_against_accession"),
                )
                return existing_value.get("_id")

            merged = merge_value_observation(
                existing_value,
                value=in_stored_sign(existing_value, item, value)
                if is_comparative
                and not in_stored_convention
                and not printed_sign_stands(statement.statement_type, item)
                else value,
                form_type=filing.form_type,
                accession_number=filing.accession_number,
                filing_date=getattr(filing, "filing_date", None),
                decimals=item.get("decimals"),
                fact_id=item.get("fact_id"),
                source=item.get("source"),
                is_comparative=is_comparative,
                only_if_revised=only_if_revised,
                reported=reported_name(item),
                sign_is_printed=printed_sign_stands(statement.statement_type, item),
            )
            if existing_val is None and existing_value.get("merged_away"):
                # a filing that shows the line on its own again (D-255)
                latest = merged.get("winning_revision") or {}
                if merged["action"] == "skip" and latest.get("value") is not None:
                    value_repo.collection.update_one(
                        {"_id": existing_value["_id"]},
                        {
                            "$set": {"value": latest["value"]},
                            "$unset": {"merged_away": ""},
                        },
                    )
                    self._note_changed_year(clean_reporting_period)
                    return existing_value.get("_id")
            if merged["action"] == "skip":
                self._note_concept_change(
                    value_repo, existing_value, reported_name(item), filing
                )
                return existing_value.get("_id")

            canonical_val = merged["value"]
            win = merged["winning_revision"]
            win_is_incoming = win.get("accession_number") == filing.accession_number
            try:
                val_differs = existing_val is None or abs(
                    float(existing_val) - float(canonical_val)
                ) > max(abs(float(canonical_val)) * 1e-6, 1.0)
            except (TypeError, ValueError):
                val_differs = existing_val != canonical_val

            eff_rp = (
                clean_reporting_period
                if (not is_comparative and win_is_incoming)
                or not existing_value.get("reporting_period")
                else existing_value.get("reporting_period")
            )
            update_fields: Dict[str, Any] = {
                "value": canonical_val,
                "reporting_period": eff_rp,
                "calculated": is_calculated,
                "is_revised": merged["is_revised"],
                "revisions": merged["revisions"],
            }
            if merged.get("as_reported") is not None:
                update_fields["as_reported"] = merged["as_reported"]
            if merged.get("revised_info") is not None:
                update_fields["revised_info"] = self._enrich_revised_info_with_evidence(
                    statement.company_cik,
                    merged,
                    filing,
                    concept=item.get("concept"),
                    label=item.get("label") or item.get("original_label"),
                    reporting_period=eff_rp,
                )

            eff_acc = (
                win.get("accession_number")
                if win.get("accession_number") is not None
                else (
                    filing.accession_number
                    if win_is_incoming
                    else existing_value.get("accession_number")
                )
            )
            eff_ft = (
                win.get("form_type")
                if win.get("form_type") is not None
                else (
                    filing.form_type
                    if win_is_incoming
                    else existing_value.get("form_type")
                )
            )
            eff_fd = (
                win.get("filing_date")
                if win.get("filing_date") is not None
                else (
                    getattr(filing, "filing_date", None)
                    if win_is_incoming
                    else existing_value.get("filing_date")
                )
            )
            if eff_acc:
                update_fields["accession_number"] = eff_acc
            if eff_ft and not (
                is_comparative
                and target_form_override
                and target_form_override != eff_ft
            ):
                update_fields["form_type"] = eff_ft
            if eff_fd:
                update_fields["filing_date"] = eff_fd
            if statement.statement_type:
                update_fields["statement_type"] = statement.statement_type
            if was_aligned:
                for mark in ("sec_html_sign", "sign_info", "sec_verification"):
                    if existing_value.get(mark):
                        update_fields[mark] = existing_value[mark]
            if win_is_incoming:
                if item.get("sec_html_sign"):
                    update_fields["sec_html_sign"] = mark_for_value(
                        item["sec_html_sign"], value, canonical_val
                    )
                    update_fields["sign_info"] = None
                    update_fields["sec_verification"] = None
                elif item.get("sign_info"):
                    update_fields["sign_info"] = mark_for_value(
                        item["sign_info"], value, canonical_val
                    )
                    update_fields["sec_html_sign"] = None
                    update_fields["sec_verification"] = None
                if item.get("source"):
                    update_fields["source"] = item.get("source")
                if item.get("fact_id"):
                    update_fields["fact_id"] = item.get("fact_id")
                if item.get("decimals") is not None:
                    update_fields["decimals"] = item.get("decimals")
                update_fields.update(reported_fields(item))

            if val_differs and existing_val is not None:
                update_fields["corrected_from"] = existing_val
                update_fields["corrected_at"] = datetime.utcnow()

            unset_fields: Dict[str, Any] = {}
            if existing_value.get("merged_away"):
                unset_fields["merged_away"] = ""
            if "earning_data" in existing_value:
                unset_fields["earning_data"] = ""
            if merged.get("revised_info") is None and "revised_info" in existing_value:
                unset_fields["revised_info"] = ""

            update_op: Dict[str, Any] = {"$set": update_fields}
            if unset_fields:
                update_op["$unset"] = unset_fields

            value_repo.collection.update_one(
                {"_id": existing_value["_id"]},
                update_op,
            )
            if is_comparative and val_differs:
                self._note_changed_year(clean_reporting_period)
            if merged["is_revised"] and merged["value_changed"]:
                if not hasattr(self, "last_revisions") or self.last_revisions is None:
                    self.last_revisions = []
                self.last_revisions.append(
                    {
                        "concept_id": str(concept_id),
                        "concept": item.get("concept"),
                        "statement_type": statement.statement_type,
                        "fiscal_year": clean_reporting_period.get("fiscal_year"),
                        "quarter": clean_reporting_period.get("quarter"),
                        "as_reported_value": (merged.get("as_reported") or {}).get(
                            "value"
                        ),
                        "revised_value": canonical_val,
                        "revised_by_accession": eff_acc,
                        "dimension_value": False,
                    }
                )
            if val_differs:
                logger.info(
                    "Upsert: updated value for concept %s: %s -> %s (period %s, accession %s, revised=%s)",
                    concept_id,
                    existing_val,
                    canonical_val,
                    clean_reporting_period.get("period_date", "unknown"),
                    eff_acc,
                    merged["is_revised"],
                )
            else:
                logger.debug(
                    "Upsert: updated dates/accession/metadata for concept %s (period %s, accession %s)",
                    concept_id,
                    clean_reporting_period.get("period_date", "unknown"),
                    eff_acc,
                )
            return existing_value["_id"]

        # Extract metadata from metadata-only dimensional facts
        metadata_from_dimensional_facts = self._extract_metadata_from_dimensional_facts(
            item
        )
        eff_decimals = (
            item.get("decimals")
            if item.get("decimals") is not None
            else metadata_from_dimensional_facts.get("decimals")
        )
        if fill_missing and self._stored_under_another_row(
            value_repo,
            self._get_concept_repo_by_form_type(effective_repo_form),
            concept_id,
            statement,
            clean_reporting_period,
            value,
        ):
            return None
        merged_new = merge_value_observation(
            None,
            value=value,
            form_type=filing.form_type,
            accession_number=filing.accession_number,
            filing_date=getattr(filing, "filing_date", None),
            decimals=eff_decimals,
            fact_id=item.get("fact_id"),
            source=item.get("source"),
            is_comparative=is_comparative,
            only_if_revised=only_if_revised,
            fill_missing=fill_missing,
            reported=reported_name(item),
        )
        if merged_new["action"] == "skip":
            return None

        value_doc = ValueDocument(
            concept_id=concept_id,
            company_cik=statement.company_cik,
            statement_type=statement.statement_type,
            form_type=effective_repo_form if is_comparative else filing.form_type,
            reporting_period=clean_reporting_period,
            value=merged_new["value"],
            created_at=statement.created_at,
            fact_id=item.get("fact_id"),  # Preserve fact_id for auditing
            decimals=eff_decimals,  # Preserve decimals from item or dimensional facts
            source=item.get("source"),
            accession_number=filing.accession_number,
            filing_date=getattr(filing, "filing_date", None),
        )

        # Add calculated field to distinguish direct vs derived data
        value_doc_dict = {**value_doc.to_dict(), **reported_fields(item)}
        if item.get("sec_html_sign"):
            value_doc_dict["sec_html_sign"] = item["sec_html_sign"]
        elif item.get("sign_info"):
            value_doc_dict["sign_info"] = item["sign_info"]
        value_doc_dict["calculated"] = is_calculated
        value_doc_dict["is_revised"] = merged_new["is_revised"]
        value_doc_dict["revisions"] = merged_new["revisions"]
        if merged_new.get("as_reported") is not None:
            value_doc_dict["as_reported"] = merged_new["as_reported"]
        if merged_new.get("revised_info") is not None:
            value_doc_dict["revised_info"] = merged_new["revised_info"]
        if filing.accession_number:
            value_doc_dict["accession_number"] = filing.accession_number
        # Insert the value (only new data)
        try:
            insert_result = value_repo.collection.insert_one(value_doc_dict)
            logger.debug(
                f"Inserted new value for concept {concept_id}, period {clean_reporting_period.get('period_date', 'unknown')}"
            )
        except runtime().duplicate_key_error:
            dup_query: Dict[str, Any] = {
                "concept_id": concept_id,
                "cik": statement.company_cik,
                "reporting_period.fiscal_year": clean_reporting_period.get(
                    "fiscal_year"
                ),
            }
            if clean_reporting_period.get("quarter") is not None:
                dup_query["reporting_period.quarter"] = clean_reporting_period[
                    "quarter"
                ]
            dup_update: Dict[str, Any] = {"$set": value_doc_dict}
            dup_update["$unset"] = {"earning_data": ""}
            value_repo.collection.update_one(dup_query, dup_update)
            logger.info(
                "Upsert (DuplicateKeyError): updated value for concept %s (period %s, accession %s)",
                concept_id,
                clean_reporting_period.get("period_date", "unknown"),
                filing.accession_number,
            )
            existing_doc = value_repo.collection.find_one(dup_query)
            return existing_doc["_id"] if existing_doc else None

        # Validate critical data preservation
        if item.get("fact_id") and not value_doc.fact_id:
            logger.warning(
                f"CRITICAL: Lost fact_id during value processing for concept_id {concept_id}"
            )
        if item.get("decimals") and not value_doc.decimals:
            logger.warning(
                f"CRITICAL: Lost decimals during value processing for concept_id {concept_id}"
            )

        # Log when we preserve metadata from dimensional facts
        if metadata_from_dimensional_facts:
            logger.debug(
                f"Preserved metadata from dimensional facts for {item.get('concept', 'unknown')}: {metadata_from_dimensional_facts}"
            )

        return insert_result.inserted_id

    @staticmethod
    def _mark_stored_balance(value_repo: Any, stored: dict, item: dict) -> dict:
        """Say on a stored value that it is a balance on a date when the filing does.

        A value loaded before D-219 may lack the mark and carry the record of a
        subtraction that never applied to it. An equal figure is not written again, so
        without this the quarterly step would subtract from it on every load.
        """
        incoming = item.get("sec_html_sign") or item.get("sign_info") or {}
        if not incoming.get("instant"):
            return stored
        name = next(
            (
                n
                for n in ("sec_html_sign", "sign_info", "sec_verification")
                if stored.get(n)
            ),
            "sign_info",
        )
        mark = stored.get(name)
        subtracted = (stored.get("derived") or {}).get("method") == "quarter_from_ytd"
        if not mark or (mark.get("instant") and not subtracted):
            return stored
        mark = {**mark, "instant": True}
        update: Dict[str, Any] = {"$set": {name: mark}}
        if subtracted:
            update["$unset"] = {"derived": ""}
        value_repo.collection.update_one({"_id": stored["_id"]}, update)
        fresh = {**stored, name: mark}
        if subtracted:
            fresh.pop("derived", None)
        return fresh

    def _named_member(self, dimension_data: dict) -> dict:
        """What the filing calls a breakdown: its member's tag and label, and the unit."""
        _, member = self._determine_segment_info(dimension_data)
        label = next(
            (
                detail.get("member_label")
                for detail in (dimension_data.get("dimension_details") or {}).values()
                if isinstance(detail, dict) and detail.get("member_qname") == member
            ),
            None,
        )
        return {
            "concept": None if member == "unknown" else member,
            "label": label,
            "unit": dimension_data.get("unit") or dimension_data.get("unit_id"),
        }

    @staticmethod
    def _note_concept_change(
        value_repo: Any, stored: dict, reported: dict, filing: Any
    ) -> None:
        """Record that a later filing gives this figure under another tag (D-237).

        Kept apart from ``revisions``: the figure did not change, and every reader
        takes two revisions for a revised value.
        """
        changes = [c for c in stored.get("concept_changes") or [] if c]
        latest = (changes[-1] if changes else stored).get("reported_concept")
        tag = reported.get("reported_concept")
        if not tag or not latest or tag == latest:
            return
        accession = getattr(filing, "accession_number", None)
        known = {stored.get("accession_number")}
        known.update(c.get("accession_number") for c in changes)
        if accession in known:
            return
        change = {
            **reported,
            "accession_number": accession,
            "form_type": getattr(filing, "form_type", None),
            "filing_date": str(getattr(filing, "filing_date", None) or "")[:10] or None,
        }
        value_repo.collection.update_one(
            {"_id": stored["_id"]}, {"$push": {"concept_changes": change}}
        )

    def _note_changed_year(self, reporting_period: Dict[str, Any]) -> None:
        """A prior year whose Q4 has to be calculated again (D-219)."""
        year = reporting_period.get("fiscal_year")
        if isinstance(year, int):
            years = getattr(self, "last_changed_years", None)
            self.last_changed_years = (years or set()) | {year}

    @staticmethod
    def _stored_under_another_row(
        value_repo: Any,
        concept_repo: Any,
        concept_id: ObjectId,
        statement: Any,
        reporting_period: Dict[str, Any],
        value: float,
    ) -> bool:
        """True when the period already holds this figure on a row with the same label
        and parent: the filer re-tagged the line, and filling the new tag's row would
        show the figure twice (D-216)."""
        query: Dict[str, Any] = {
            "cik": statement.company_cik,
            "statement_type": statement.statement_type,
            "reporting_period.fiscal_year": reporting_period.get("fiscal_year"),
            "value": value,
        }
        if reporting_period.get("quarter") is not None:
            query["reporting_period.quarter"] = reporting_period["quarter"]
        try:
            others = [
                doc.get("concept_id")
                for doc in value_repo.collection.find(query, {"concept_id": 1})
                if doc.get("concept_id") != concept_id
            ]
            own = concept_repo.collection.find_one({"_id": concept_id}) or {}
            rows = (
                list(concept_repo.collection.find({"_id": {"$in": others}}))
                if others
                else []
            )
        except (AttributeError, TypeError):  # a store that cannot list rows
            return False

        def line(doc: Dict[str, Any]) -> tuple:
            return (
                bool(doc.get("dimension_concept")),
                (clean_label(doc.get("label")) or "").lower(),
                str(parent_path_of(doc.get("path")) or ""),
            )

        return bool(own.get("label")) and any(line(r) == line(own) for r in rows)

    def _create_dimensional_value_record(
        self,
        dimensional_concept_id: ObjectId,
        statement,
        filing,
        dimension_data: dict,
        replace_existing: bool = False,
        *,
        is_comparative: bool = False,
        only_if_revised: bool = False,
        fill_missing: bool = False,
        target_form_override: Optional[str] = None,
    ) -> None:
        """
        Create or revision-merge a dimensional value record with duplicate prevention
        and Original vs. Revised tracking.
        """
        ytd_quarter = cumulative_cashflow_quarter(
            statement.statement_type, filing.form_type, statement.reporting_period
        )
        # a segment note may give the quarter itself; only a year-to-date
        # figure is reduced by the earlier quarters
        if (
            not is_comparative
            and ytd_quarter
            and (
                dimension_data.get("sec_html_sign")
                or dimension_data.get("sign_info")
                or {}
            ).get("ytd")
        ):
            self._store_dimensional_quarter(
                dimensional_concept_id, statement, filing, dimension_data, ytd_quarter
            )
            return None
        from gotham.application.normalization.revisions.revision_tracker import (
            merge_value_observation,
        )

        effective_repo_form = target_form_override or filing.form_type
        # Clean reporting_period — keep only canonical fields (same as regular values)
        _ALLOWED_RP_KEYS = {"end_date", "period_date", "fiscal_year", "quarter"}
        clean_reporting_period = {
            k: v
            for k, v in (statement.reporting_period or {}).items()
            if k in _ALLOWED_RP_KEYS
        }
        if _is_annual_form_type(effective_repo_form):
            clean_reporting_period.pop("quarter", None)

        # Never insert values for polluted 404/555 concepts (mirrors earning_agent)
        concept_repo = self._get_concept_repo_by_form_type(effective_repo_form)
        finder = getattr(concept_repo, "find_by_id", None)
        dim_doc = finder(dimensional_concept_id) if callable(finder) else None
        if dim_doc and is_polluted_path(dim_doc.get("path")):
            logger.info(
                "Skipping dimensional value write for polluted concept %s with path %s",
                dimensional_concept_id,
                dim_doc.get("path"),
            )
            return

        # Get the appropriate value repository based on form type
        value_repo = self._get_value_repo_by_form_type(effective_repo_form)

        existing_value = value_repo.find_dimensional_existing_value(
            dimensional_concept_id,
            clean_reporting_period,
            company_cik=statement.company_cik,
        )
        new_val = dimension_data.get("value")
        if new_val is None:
            return
        named = self._named_member(dimension_data)

        if existing_value:
            existing_value = self._hydrate_existing_filing_dates(existing_value)
            existing_val = existing_value.get("value")

            dim_item = {
                "concept": (dim_doc or {}).get("concept"),
                "label": (dim_doc or {}).get("label") or dimension_data.get("label"),
                "sec_html_sign": dimension_data.get("sec_html_sign"),
            }
            stale_heal = self._is_legacy_stale_extraction(
                statement.company_cik,
                existing_value,
                float(new_val),
                filing.accession_number,
                dim_item,
            )
            if stale_heal is not None:
                healed_val = float(new_val)
                orig_as_rep = (
                    dict(existing_value["as_reported"])
                    if isinstance(existing_value.get("as_reported"), dict)
                    else {
                        "value": healed_val,
                        "accession_number": existing_value.get("accession_number"),
                        "form_type": existing_value.get("form_type"),
                        "filing_date": existing_value.get("filing_date"),
                    }
                )
                orig_as_rep["value"] = healed_val
                healed_fields: Dict[str, Any] = {
                    "value": healed_val,
                    "as_reported": orig_as_rep,
                    "is_revised": False,
                    "revisions": [orig_as_rep],
                    "legacy_correction": stale_heal,
                    **_mark_of(dimension_data),
                    "corrected_from": existing_val,
                    "corrected_at": datetime.utcnow(),
                }
                healed_fields.update(_names_of(orig_as_rep))
                if existing_value.get("filing_date"):
                    healed_fields["filing_date"] = existing_value["filing_date"]
                value_repo.collection.update_one(
                    {"_id": existing_value["_id"]},
                    {"$set": healed_fields, "$unset": {"revised_info": ""}},
                )
                logger.info(
                    "Healed stale legacy dimensional DB value for %s: %s -> %s (verified against original %s; XBRL_MAPPING_DIFFERENCE)",
                    dim_item.get("concept") or dimensional_concept_id,
                    existing_val,
                    healed_val,
                    stale_heal.get("verified_against_accession"),
                )
                return

            merged = merge_value_observation(
                existing_value,
                value=in_stored_sign(existing_value, dimension_data, float(new_val))
                if is_comparative
                and not printed_sign_stands(statement.statement_type, dimension_data)
                else float(new_val),
                form_type=filing.form_type,
                accession_number=filing.accession_number,
                filing_date=getattr(filing, "filing_date", None),
                decimals=dimension_data.get("decimals"),
                fact_id=dimension_data.get("fact_id"),
                source=dimension_data.get("source"),
                is_comparative=is_comparative,
                only_if_revised=only_if_revised,
                reported=reported_name(named),
            )
            if merged["action"] == "skip":
                self._note_concept_change(
                    value_repo, existing_value, reported_name(named), filing
                )
                return

            canonical_val = merged["value"]
            win = merged["winning_revision"]
            win_is_incoming = win.get("accession_number") == filing.accession_number
            try:
                val_differs = existing_val is None or abs(
                    float(existing_val) - float(canonical_val)
                ) > max(abs(float(canonical_val)) * 1e-6, 1.0)
            except (TypeError, ValueError):
                val_differs = existing_val != canonical_val

            eff_rp = (
                clean_reporting_period
                if (not is_comparative and win_is_incoming)
                or not existing_value.get("reporting_period")
                else existing_value.get("reporting_period")
            )
            replacement: Dict[str, Any] = {
                "reporting_period": eff_rp,
                "calculated": False,
                "dimension_value": True,
                "concept_id": dimensional_concept_id,
                "value": canonical_val,
                "is_revised": merged["is_revised"],
                "revisions": merged["revisions"],
            }
            if merged.get("as_reported") is not None:
                replacement["as_reported"] = merged["as_reported"]
            if merged.get("revised_info") is not None:
                replacement["revised_info"] = self._enrich_revised_info_with_evidence(
                    statement.company_cik,
                    merged,
                    filing,
                    concept=(dim_doc or {}).get("concept"),
                    label=(dim_doc or {}).get("label") or dimension_data.get("label"),
                    reporting_period=eff_rp,
                )

            eff_acc = (
                win.get("accession_number")
                if win.get("accession_number") is not None
                else (
                    filing.accession_number
                    if win_is_incoming
                    else existing_value.get("accession_number")
                )
            )
            eff_ft = (
                win.get("form_type")
                if win.get("form_type") is not None
                else (
                    filing.form_type
                    if win_is_incoming
                    else existing_value.get("form_type")
                )
            )
            eff_fd = (
                win.get("filing_date")
                if win.get("filing_date") is not None
                else (
                    getattr(filing, "filing_date", None)
                    if win_is_incoming
                    else existing_value.get("filing_date")
                )
            )
            if eff_ft and not (
                is_comparative
                and target_form_override
                and target_form_override != eff_ft
            ):
                replacement["form_type"] = eff_ft
            if statement.statement_type:
                replacement["statement_type"] = statement.statement_type
            if eff_acc:
                replacement["accession_number"] = eff_acc
            if eff_fd:
                replacement["filing_date"] = eff_fd
            if win_is_incoming:
                if dimension_data.get("sec_html_sign"):
                    replacement["sec_html_sign"] = mark_for_value(
                        dimension_data["sec_html_sign"], float(new_val), canonical_val
                    )
                    replacement["sign_info"] = None
                elif dimension_data.get("sign_info"):
                    replacement["sign_info"] = mark_for_value(
                        dimension_data["sign_info"], float(new_val), canonical_val
                    )
                    replacement["sec_html_sign"] = None
                if dimension_data.get("fact_id") is not None:
                    replacement["fact_id"] = dimension_data.get("fact_id")
                if dimension_data.get("decimals") is not None:
                    replacement["decimals"] = dimension_data.get("decimals")
                replacement.update(reported_fields(named))

            if val_differs and existing_val is not None:
                replacement["corrected_from"] = existing_val
                replacement["corrected_at"] = datetime.utcnow()

            unset_fields: Dict[str, Any] = {"dimensional_concept_id": ""}
            if "earning_data" in existing_value:
                unset_fields["earning_data"] = ""
            if merged.get("revised_info") is None and "revised_info" in existing_value:
                unset_fields["revised_info"] = ""
            update_op: Dict[str, Any] = {
                "$set": replacement,
                "$unset": unset_fields,
            }

            value_repo.collection.update_one({"_id": existing_value["_id"]}, update_op)
            if is_comparative and val_differs:
                self._note_changed_year(clean_reporting_period)
            if merged["is_revised"] and merged["value_changed"]:
                if not hasattr(self, "last_revisions") or self.last_revisions is None:
                    self.last_revisions = []
                self.last_revisions.append(
                    {
                        "concept_id": str(dimensional_concept_id),
                        "concept": (dim_doc or {}).get("concept"),
                        "statement_type": statement.statement_type,
                        "fiscal_year": clean_reporting_period.get("fiscal_year"),
                        "quarter": clean_reporting_period.get("quarter"),
                        "as_reported_value": (merged.get("as_reported") or {}).get(
                            "value"
                        ),
                        "revised_value": canonical_val,
                        "revised_by_accession": eff_acc,
                        "dimension_value": True,
                    }
                )
            if val_differs:
                logger.info(
                    "Upsert: updated dimensional value for %s: %s -> %s (period %s, accession %s, revised=%s)",
                    dimensional_concept_id,
                    existing_val,
                    canonical_val,
                    clean_reporting_period.get("period_date", "unknown"),
                    eff_acc,
                    merged["is_revised"],
                )
            else:
                logger.debug(
                    "Upsert: updated dimensional metadata/dates for %s (period %s, accession %s)",
                    dimensional_concept_id,
                    clean_reporting_period.get("period_date", "unknown"),
                    eff_acc,
                )
            return

        if fill_missing and self._stored_under_another_row(
            value_repo,
            concept_repo,
            dimensional_concept_id,
            statement,
            clean_reporting_period,
            float(new_val),
        ):
            return
        merged_new = merge_value_observation(
            None,
            value=float(new_val),
            form_type=filing.form_type,
            accession_number=filing.accession_number,
            filing_date=getattr(filing, "filing_date", None),
            decimals=dimension_data.get("decimals"),
            fact_id=dimension_data.get("fact_id"),
            source=dimension_data.get("source"),
            is_comparative=is_comparative,
            only_if_revised=only_if_revised,
            fill_missing=fill_missing,
            reported=reported_name(named),
        )
        if merged_new["action"] == "skip":
            return

        dimensional_value_doc = ValueDocument(
            concept_id=dimensional_concept_id,
            company_cik=statement.company_cik,
            statement_type=statement.statement_type,
            form_type=effective_repo_form if is_comparative else filing.form_type,
            reporting_period=clean_reporting_period,
            value=merged_new["value"],
            created_at=statement.created_at,
            dimension_value=True,
            fact_id=dimension_data.get("fact_id"),
            decimals=dimension_data.get("decimals"),
            accession_number=filing.accession_number,
            filing_date=getattr(filing, "filing_date", None),
        )

        value_doc_dict = {**dimensional_value_doc.to_dict(), **reported_fields(named)}
        if dimension_data.get("sec_html_sign"):
            value_doc_dict["sec_html_sign"] = dimension_data["sec_html_sign"]
        elif dimension_data.get("sign_info"):
            value_doc_dict["sign_info"] = dimension_data["sign_info"]
        value_doc_dict["calculated"] = False
        value_doc_dict["is_revised"] = merged_new["is_revised"]
        value_doc_dict["revisions"] = merged_new["revisions"]
        if merged_new.get("as_reported") is not None:
            value_doc_dict["as_reported"] = merged_new["as_reported"]
        if merged_new.get("revised_info") is not None:
            value_doc_dict["revised_info"] = merged_new["revised_info"]
        value_doc_dict.pop("dimensional_concept_id", None)
        if filing.accession_number:
            value_doc_dict["accession_number"] = filing.accession_number
        try:
            value_repo.collection.insert_one(value_doc_dict)
            logger.debug(
                f"Created dimensional value: {dimension_data.get('value')} for concept_id {dimensional_concept_id}"
            )
        except runtime().duplicate_key_error:
            dup_query: Dict[str, Any] = {
                "concept_id": dimensional_concept_id,
                "cik": statement.company_cik,
                "reporting_period.fiscal_year": clean_reporting_period.get(
                    "fiscal_year"
                ),
            }
            if clean_reporting_period.get("quarter") is not None:
                dup_query["reporting_period.quarter"] = clean_reporting_period[
                    "quarter"
                ]
            dup_unset: Dict[str, Any] = {"dimensional_concept_id": ""}
            if "earning_data" in value_doc_dict:
                dup_unset["earning_data"] = ""
            dup_update: Dict[str, Any] = {
                "$set": value_doc_dict,
                "$unset": dup_unset,
            }
            value_repo.collection.update_one(dup_query, dup_update)
            logger.info(
                "Upsert (DuplicateKeyError): updated dimensional value for %s (period %s, accession %s)",
                dimensional_concept_id,
                clean_reporting_period.get("period_date", "unknown"),
                filing.accession_number,
            )

    def _store_dimensional_quarter(
        self,
        concept_id: ObjectId,
        statement,
        filing,
        dimension_data: dict,
        quarter: int,
    ) -> None:
        """Store a segment's 3-month value: year to date less the stored quarters.

        Nothing is written unless every earlier quarter's cash flow is stored; a
        segment absent from a stored quarter counts as zero there.
        """
        evidence = evidence_of(dimension_data)
        ytd = dimension_data.get("value")
        if ytd is None or evidence is None:
            return
        values = self._get_value_repo_by_form_type(filing.form_type).collection
        period = statement.reporting_period or {}
        base = {
            "cik": statement.company_cik,
            "reporting_period.fiscal_year": period.get("fiscal_year"),
        }
        inputs = [{"role": f"q{quarter}_ytd", "value": ytd, "evidence": evidence}]
        prior = []
        for q in range(1, quarter):
            in_quarter = {**base, "reporting_period.quarter": q}
            loaded = values.find_one(
                {**in_quarter, "statement_type": statement.statement_type}
            )
            if loaded is None:
                return
            row = values.find_one({**in_quarter, "concept_id": concept_id})
            prior.append(row["value"] if row else 0.0)
            inputs.append(
                {
                    "role": f"q{q}",
                    "quarter": q,
                    "value": prior[-1],
                    "evidence": evidence_of(row) if row else dict(NOT_REPORTED),
                }
            )
        derived = derivation("quarter_from_ytd", inputs)
        if derived is None:
            return
        values.update_one(
            {**base, "reporting_period.quarter": quarter, "concept_id": concept_id},
            {
                "$set": {
                    "value": quarter_from_ytd(ytd, prior),
                    "derived": derived,
                    "calculated": True,
                    "statement_type": statement.statement_type,
                    "form_type": filing.form_type,
                    "accession_number": filing.accession_number,
                    **reported_fields(self._named_member(dimension_data)),
                    "dimension_value": True,
                    "reporting_period": {
                        k: period[k]
                        for k in ("end_date", "period_date", "fiscal_year", "quarter")
                        if k in period
                    },
                },
                "$setOnInsert": {"created_at": datetime.utcnow()},
            },
            upsert=True,
        )
