"""The one place a row's concept name and label change, while historical tags live in ``company_lines.concepts``.

Every way two rows turn out to be one line (reused by name, label, line_id, stem or
the LLM; a duplicate row coalesced; a concept promoted; the company merge) ends
here, so the rule cannot drift between paths:

* the newest filing's concept name and label are the row's own on ``normalized_concepts_*``;
* ``normalized_concepts_*`` never stores ``aliases``; historical tags are recorded in
  ``company_lines.concepts``;
* the kept row's surviving ``company_lines`` document holds all historical tags, and
  any absorbed line points at it via ``company_lines.merged_into``.

Which side is newest is decided here too, from the periods the rows hold values for.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence

from gotham.domain.concepts.line_survivors import (
    build_survivor_map,
    load_survivor_map,
    survivor,
)
from gotham.domain.concepts.primary_name import merge_names

__all__ = [
    "apply_names",
    "incoming_is_newer",
    "line_concepts_map",
    "matching_line_ids",
    "name_updates",
    "period_span",
    "record_row_concepts",
    "row_extra_concepts",
    "row_is_newer",
]


def line_concepts_map(
    db: Any, cik: Optional[str], statement_type: Optional[str] = None
) -> dict[str, list[str]]:
    """Return ``{line_id: [concepts...]}`` from ``company_lines`` for ``cik``.

    Concepts of absorbed lines are also folded into their surviving ``line_id``.
    """
    if db is None or not cik:
        return {}
    try:
        col = db["company_lines"]
        flt: dict[str, Any] = {"cik": cik}
        if statement_type:
            flt["statement_type"] = statement_type
        docs = list(col.find(flt, {"line_id": 1, "concepts": 1, "merged_into": 1}))
        smap = build_survivor_map(docs)
        out: dict[str, list[str]] = {}
        for d in docs:
            lid = d.get("line_id")
            if not lid:
                continue
            lid_str = str(lid)
            tags = [str(c) for c in (d.get("concepts") or []) if c]
            out[lid_str] = list(dict.fromkeys([*out.get(lid_str, []), *tags]))
            surv = survivor(smap, lid_str)
            if surv != lid_str and tags:
                out[surv] = list(dict.fromkeys([*out.get(surv, []), *tags]))
        return out
    except Exception:
        return {}


def row_extra_concepts(
    row: Mapping[str, Any],
    line_concepts: Optional[Mapping[str, Sequence[str]]] = None,
    survivor_map: Optional[Mapping[str, str]] = None,
) -> list[str]:
    """All known historical tags of ``row`` from ``company_lines`` (excluding ``row.concept``)."""
    if not line_concepts:
        return []
    primary = str(row.get("concept") or "")
    lid = row.get("line_id")
    if not lid:
        return []
    lid_str = str(lid)
    lids = [lid_str]
    if survivor_map:
        surv = survivor(survivor_map, lid_str)
        if surv != lid_str:
            lids.append(surv)
    seen: list[str] = []
    for candidate in lids:
        for tag in line_concepts.get(candidate, ()):
            if tag and tag != primary and tag not in seen:
                seen.append(tag)
    return seen


def matching_line_ids(
    db: Any, cik: str, statement_type: str, tags: Iterable[str]
) -> list[str]:
    """Return surviving ``line_id``s in ``company_lines`` whose ``concepts`` include any of ``tags``."""
    tag_list = [str(t) for t in tags if t]
    if db is None or not cik or not tag_list:
        return []
    try:
        raw = [
            str(lid)
            for lid in db["company_lines"].distinct(
                "line_id",
                {
                    "cik": cik,
                    "statement_type": statement_type,
                    "concepts": {"$in": tag_list},
                },
            )
            if lid
        ]
        if not raw:
            return []
        smap = load_survivor_map(db, cik)
        return list(dict.fromkeys(survivor(smap, lid) for lid in raw))
    except Exception:
        return []


def record_row_concepts(
    concepts_col: Any, row: Mapping[str, Any], *tags: Optional[str]
) -> bool:
    """Record ``tags`` onto ``row``'s ``company_lines.concepts`` entry.

    Returns True when at least one new tag was added to ``company_lines``.
    """
    clean = [str(t) for t in dict.fromkeys(tags) if t]
    if not clean or concepts_col is None:
        return False
    db = getattr(concepts_col, "database", None)
    if db is None:
        return False
    lid = row.get("line_id")
    if not lid and row.get("_id") is not None:
        col_name = str(getattr(concepts_col, "name", "") or "")
        cik = row.get("cik")
        stmt = row.get("statement_type")
        if (
            cik
            and stmt in ("income", "balancesheet", "cashflow")
            and col_name
            in ("normalized_concepts_annual", "normalized_concepts_quarterly")
        ):
            cadence = "annual" if col_name.endswith("_annual") else "quarterly"
            try:
                from gotham.application.normalization.runtime import runtime
                from gotham.domain.concepts.company_line import plan_lines

                repo = runtime().company_lines(db)
                plan = plan_lines(
                    repo.rows(str(cik), str(stmt), cadence),
                    repo.lines(str(cik), str(stmt)),
                    cadence,
                )
                refused = {
                    fields["line_id"]
                    for row_id, fields in plan.rows.items()
                    if not repo.stamp_row(cadence, row_id, fields)
                }
                repo.save_lines(
                    [ln for i, ln in plan.lines.items() if i not in refused]
                )
            except Exception:
                pass
        try:
            fresh = concepts_col.find_one({"_id": row["_id"]}, {"line_id": 1})
            lid = (fresh or {}).get("line_id")
        except Exception:
            lid = None
    if not lid:
        return False
    smap = load_survivor_map(db, str(row.get("cik") or ""))
    target_lid = survivor(smap, str(lid))
    try:
        res = db["company_lines"].update_one(
            {"line_id": target_lid},
            {"$addToSet": {"concepts": {"$each": clean}}},
        )
        return bool(getattr(res, "modified_count", 0))
    except Exception:
        return False


def period_span(values: Any, row_id: Any) -> tuple[Optional[str], Optional[str]]:
    """``(first, last)`` period dates stored for ``row_id``; ``(None, None)`` if none."""
    if values is None or row_id is None:
        return None, None
    try:
        docs = list(values.find({"concept_id": row_id}, {"reporting_period": 1}))
    except (AttributeError, TypeError):  # a store that cannot list values
        return None, None
    ends = []
    for doc in docs:
        rp = doc.get("reporting_period") if isinstance(doc, dict) else None
        if not isinstance(rp, dict):
            continue
        end = rp.get("period_date") or rp.get("end_date")
        if end:
            ends.append(str(end)[:10])
    return (min(ends), max(ends)) if ends else (None, None)


def incoming_is_newer(values: Any, row_id: Any, incoming_end: Optional[str]) -> bool:
    """Does a fact ending ``incoming_end`` come after everything the row holds?"""
    _, last = period_span(values, row_id)
    if not incoming_end or not last:
        return True
    return str(incoming_end)[:10] > last


def row_is_newer(values: Any, row_id: Any, other_id: Any) -> bool:
    """Is ``other_id`` the newer of two stored rows (later last period, then later first)?"""
    first, last = period_span(values, row_id)
    o_first, o_last = period_span(values, other_id)
    return (o_last or "", o_first or "") > (last or "", first or "")


def name_updates(
    stored: Mapping[str, Any],
    other: Mapping[str, Any],
    other_is_newer: bool,
) -> dict[str, Any]:
    """The ``concept`` / ``label`` fields of ``stored`` that change when ``other``
    is merged into it. ``aliases`` is never written onto ``normalized_concepts_*``."""
    named = merge_names(other, stored) if other_is_newer else merge_names(stored, other)
    updates: dict[str, Any] = {}
    if named.concept and named.concept != stored.get("concept"):
        updates["concept"] = named.concept
    if named.label and named.label != stored.get("label"):
        updates["label"] = named.label
    return updates


def apply_names(
    concepts: Any,
    row_id: Any,
    stored: Mapping[str, Any],
    other: Mapping[str, Any],
    other_is_newer: bool,
) -> dict[str, Any]:
    """Write :func:`name_updates` onto ``stored``, link absorbed ``company_lines``,
    and record tags on the surviving ``company_lines`` doc."""
    updates = name_updates(stored, other, other_is_newer)
    if updates:
        concepts.update_one({"_id": row_id}, {"$set": updates})
    extra_tags: list[Optional[str]] = [stored.get("concept"), other.get("concept")]
    db = getattr(concepts, "database", None)
    src_lid = other.get("line_id")
    tgt_lid = stored.get("line_id")
    if src_lid and not tgt_lid:
        # Winner was created before keep_company_lines assigned it a line_id:
        # inherit the loser's line_id so it is never orphaned.
        concepts.update_one({"_id": row_id}, {"$set": {"line_id": str(src_lid)}})
        tgt_lid = src_lid
        stored = {**stored, "line_id": str(src_lid)}
    if db is not None and src_lid and tgt_lid and str(src_lid) != str(tgt_lid):
        try:
            cik = str(stored.get("cik") or other.get("cik") or "")
            smap = load_survivor_map(db, cik)
            surv_tgt = survivor(smap, str(tgt_lid))
            if str(src_lid) != surv_tgt:
                src_line = db["company_lines"].find_one(
                    {"line_id": str(src_lid)}, {"concepts": 1}
                )
                if src_line:
                    extra_tags.extend(src_line.get("concepts") or [])
                db["company_lines"].update_one(
                    {"line_id": str(src_lid)},
                    {
                        "$set": {
                            "merged_into": {
                                "line_id": surv_tgt,
                                "by": "load",
                                "at": datetime.now(timezone.utc),
                            }
                        }
                    },
                )
                # Keep the other cadence aligned when it holds src_lid without surv_tgt
                # so keep_lines_of_company does not immediately wipe merged_into.
                col_name = getattr(concepts, "name", "")
                other_col = (
                    "normalized_concepts_quarterly"
                    if col_name == "normalized_concepts_annual"
                    else "normalized_concepts_annual"
                    if col_name == "normalized_concepts_quarterly"
                    else None
                )
                if other_col and cik:
                    ocol = db[other_col]
                    if ocol.count_documents({"cik": cik, "line_id": surv_tgt}) == 0:
                        ocol.update_many(
                            {"cik": cik, "line_id": str(src_lid)},
                            {"$set": {"line_id": surv_tgt}},
                        )
        except Exception:
            pass
    record_row_concepts(concepts, stored, *extra_tags)
    return updates
