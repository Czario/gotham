"""``FinancialNormalizationService``: record the concept names a filing used (``--fill-aliases``).

A stored row keeps every name its line was reported under in ``aliases``. A normal load
writes them as filings arrive; this pass reads a filing that is already loaded and does
the same, without touching a value or creating a row (D-231).
"""

from typing import Any, Dict, List

from gotham.application.normalization.row_naming import (
    incoming_is_newer,
    name_updates,
)
from gotham.application.normalization.service_base import ServiceMixinBase
from gotham.domain.concepts.labels import clean_label, shared_labels
from gotham.domain.concepts.primary_name import period_end


class AliasMixin(ServiceMixinBase):
    """Mixin of ``FinancialNormalizationService``: names from stored filings."""

    def record_bundle_aliases(self, bundle: Any) -> List[Dict[str, Any]]:
        """Match every line of ``bundle`` (its own period and the comparative columns)
        to a stored row and record the name it used.

        The row is found as in a normal load (exact name, alias, same tag under another
        prefix, label). The newest period names the row and older names become
        aliases (D-213). Nothing else is written. Returns one entry per line:
        ``{"concept", "action", ...}`` with action ``named`` (the row's names changed),
        ``known`` (already recorded) or ``unmatched`` (no stored row).
        """
        groups = [(bundle.form_type, list(bundle.concepts or []))]
        for sl in getattr(bundle, "comparative_periods", None) or []:
            groups.append(
                (
                    sl.get("target_form_type") or bundle.form_type,
                    sl.get("concepts") or [],
                )
            )
        results: List[Dict[str, Any]] = []
        for form_type, items in groups:
            concept_repo = self._get_concept_repo_by_form_type(form_type)
            value_repo = self._get_value_repo_by_form_type(form_type)
            lines = [
                i
                for i in items
                if i.get("concept")
                and not str(i["concept"]).split(":")[-1].endswith("Abstract")
                and not i.get("abstract")
            ]
            ambiguous = shared_labels(lines)
            reserved = {str(i["concept"]) for i in lines}
            for item in lines:
                name = str(item["concept"])
                label = item.get("label")
                scoped = name.startswith("custom:")
                shared = (clean_label(label) or "").lower() in ambiguous
                existing = concept_repo.find_existing(
                    bundle.company_cik,
                    bundle.statement_type,
                    name,
                    dimension_concept=False,
                    parent_concept=item.get("parent_concept") if scoped else None,
                    label=None if shared else label,
                    label_parent=item.get("parent_concept"),
                    reserved_concepts=reserved,
                )
                if not existing:
                    results.append({"concept": name, "action": "unmatched"})
                    continue
                names = name_updates(
                    existing,
                    {"concept": name, "label": label},
                    incoming_is_newer(
                        getattr(value_repo, "collection", None),
                        existing["_id"],
                        period_end(item.get("end_date") or item.get("period")),
                    ),
                    {
                        "period": period_end(
                            item.get("end_date") or item.get("period")
                        ),
                        "accession": getattr(bundle, "accession_number", None),
                        "source": "filing",
                    },
                )
                names.pop("label", None)  # this pass records names, not wording
                if not names:
                    results.append({"concept": name, "action": "known"})
                    continue
                concept_repo.collection.update_one(
                    {"_id": existing["_id"]}, {"$set": names}
                )
                results.append(
                    {
                        "concept": name,
                        "action": "named",
                        "row": str(existing["_id"]),
                        "row_concept": existing.get("concept"),
                        "named_by": name,
                        "changes": sorted(names),
                    }
                )
        return results
