"""In-place ADK Hierarchy Agent repair for already-stored company hierarchies.

Triggered via ``--fix-hierarchy`` / ``--fix-hi`` on the CLI. Rebuilds
``path``, ``order_key``, ``parent_concept``, and ``parent_concept_id`` on
existing ``normalized_concepts_quarterly`` / ``normalized_concepts_annual``
documents using the ADK Hierarchy Agent + SEC ``.htm`` table tools.

FA-1 (D-73): the agent's proposal is a plan. By default nothing is written
(dry run: the result lists every change). With ``apply=True`` the proposal
must pass ``validate_fix_proposal`` (every stored concept placed exactly once,
parents known, no cycles, merges only between stored concepts), the affected
documents are copied to ``hierarchy_fix_backups`` first, and only then are
merges (which move or delete ``concept_values_*`` rows) and placements
written. ``restore_hierarchy_backup`` puts a backup back.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from bson import ObjectId

from gotham.harness.tools.schema import JsonArray, JsonObject, Tool, loads_if_str

from gotham.application.filings.agents.hierarchy.prompts import (
    AGENTIC_HIERARCHY_SYSTEM_PROMPT,
)
from gotham.harness.loop.filings_loop import run_agent_loop
from gotham.application.filings.tools.html_table import build_html_table_tools
from gotham.application.filings.steps.hierarchy import _materialize
from gotham.application.normalization.row_naming import (
    record_row_concepts,
)
from gotham.domain.concepts.line_survivors import load_survivor_map, survivor
from gotham.domain.concepts.placement import place
from gotham.domain.concepts.row_identity import owner_row_of, parent_path_of

logger = logging.getLogger(__name__)


def _latest_accession_for(
    db: Any, cadence: str, cik: str, statement_type: str
) -> Optional[str]:
    vcol = db[f"concept_values_{cadence}"]
    doc = vcol.find_one(
        {
            "cik": cik,
            "statement_type": statement_type,
            "accession_number": {"$exists": True, "$ne": None},
        },
        sort=[("reporting_period.fiscal_year", -1), ("reporting_period.quarter", -1)],
        projection={"accession_number": 1},
    )
    return doc.get("accession_number") if doc else None


BACKUP_COLLECTION = "hierarchy_fix_backups"
_PLACEMENT_FIELDS = (
    "path",
    "order_key",
    "level",
    "hierarchy_level",
)


def validate_fix_proposal(
    stored_concepts: list[str], rows: Any, merges: dict[str, str]
) -> list[str]:
    """Problems with a proposed hierarchy; empty when it may be applied.

    Every stored main concept that is not merged away is placed exactly once;
    only stored concepts and new ``custom:`` group headings are placed (a heading
    needs a parent); each parent is a placed concept; there is
    no parent cycle; merge sources and targets are stored concepts and a
    target is not itself merged away.
    """
    problems: list[str] = []
    stored = list(dict.fromkeys(c for c in stored_concepts if c))
    stored_set = set(stored)
    for src, tgt in merges.items():
        if src not in stored_set:
            problems.append(f"merge source is not a stored concept: {src}")
        if tgt not in stored_set:
            problems.append(f"merge target is not a stored concept: {tgt}")
        elif tgt in merges:
            problems.append(f"merge target {tgt} is itself merged away")
    if not isinstance(rows, list):
        return problems + ["rows must be a list"]
    parents: dict[str, Optional[str]] = {}
    seen: list[str] = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("concept"):
            problems.append("row without a concept")
            continue
        c = str(r["concept"])
        if c in parents:
            problems.append(f"placed more than once: {c}")
            continue
        if c in merges:
            problems.append(f"{c} is placed but merged away")
        elif c not in stored_set:
            if not c.startswith("custom:"):
                problems.append(f"not a stored concept: {c}")
            elif not r.get("parent"):
                problems.append(f"new heading without a parent: {c}")
        parents[c] = r.get("parent") or None
        seen.append(c)
    for c in seen:
        p = parents[c]
        if p is None:
            continue
        if p in merges:
            problems.append(f"parent {p} of {c} was merged away")
        elif p not in parents:
            problems.append(f"unknown parent {p} of {c}")
        elif p.startswith("custom:") and p not in stored_set:
            problems.append(f"new heading {p} may only group dimensional members")
    for c in stored:
        if c not in merges and c not in parents:
            problems.append(f"not placed: {c}")
    for start in seen:
        chain, cur = [start], parents.get(start)
        while cur is not None and cur in parents:
            if cur in chain:
                loop = chain[chain.index(cur) :] + [cur]
                if min(loop[:-1]) == start:  # report each cycle once
                    problems.append("cycle: " + " -> ".join(loop))
                break
            chain.append(cur)
            cur = parents.get(cur)
    return problems


def restore_hierarchy_backup(db: Any, backup_id: Any) -> dict[str, int]:
    """Put back the concept and value documents saved before an apply."""
    backup = db[BACKUP_COLLECTION].find_one({"_id": backup_id})
    if not backup:
        raise KeyError(f"no hierarchy backup {backup_id}")
    cadence = backup["cadence"]
    ccol = db[f"normalized_concepts_{cadence}"]
    vcol = db[f"concept_values_{cadence}"]
    for added in backup.get("added_concept_ids") or []:
        ccol.delete_one({"_id": added})
    for doc in backup["concepts"]:
        ccol.replace_one({"_id": doc["_id"]}, doc, upsert=True)
    for doc in backup["values"]:
        vcol.replace_one({"_id": doc["_id"]}, doc, upsert=True)
    return {"concepts": len(backup["concepts"]), "values": len(backup["values"])}


def fix_company_statement_hierarchy(
    db: Any,
    cik: str,
    ticker: str,
    cadence: str,
    statement_type: str,
    *,
    html_dir: Optional[str] = None,
    chat_llm: Any = None,
    verifier_llm: Any = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Re-run the ADK Hierarchy Agent for ``(cik, cadence, statement_type)``.

    Dry run unless *apply*: the result's ``changes`` lists every placement and
    merge either way; ``applied`` says whether anything was written.
    """
    ccol = db[f"normalized_concepts_{cadence}"]
    vcol = db[f"concept_values_{cadence}"]

    stored = list(ccol.find({"cik": cik, "statement_type": statement_type}))
    if not stored:
        return {
            "updated": 0,
            "merged": 0,
            "skipped": True,
            "dry_run": not apply,
            "applied": False,
            "changes": [],
        }

    stored.sort(
        key=lambda r: (str(r.get("order_key") or "z"), str(r.get("path") or ""))
    )
    main_docs = [d for d in stored if not d.get("dimension_concept")]
    dim_docs = [d for d in stored if d.get("dimension_concept")]
    by_concept_main = {d.get("concept"): d for d in main_docs if d.get("concept")}

    proposal: dict[str, Any] = {"rows": None, "dims": None, "merges": {}}

    def propose_hierarchy(
        rows_json: JsonArray, dims_json: JsonArray | None = None
    ) -> str:
        """Record the full corrected hierarchy for all stored main rows and dims."""
        try:
            rows = loads_if_str(rows_json or [])
            dims = loads_if_str(dims_json or [])
        except json.JSONDecodeError as exc:
            return f"Invalid JSON: {exc}"
        if not isinstance(rows, list) or not rows:
            return "Error: rows_json must be a non-empty JSON array."
        proposal["rows"] = rows
        proposal["dims"] = dims if isinstance(dims, list) else []
        return f"OK — recorded {len(rows)} row(s) and {len(proposal['dims'])} dim(s). Call finalize_hierarchy() now."

    def decide_mapping(concept_json: JsonObject) -> str:
        """Merge a duplicate stored concept into another stored concept."""
        try:
            parsed = loads_if_str(concept_json)
        except json.JSONDecodeError as exc:
            return f"Invalid JSON: {exc}"
        src = parsed.get("concept")
        tgt = parsed.get("same_as")
        if not src or not tgt or src == tgt:
            return (
                "Error: provide distinct 'concept' and 'same_as' stored concept names."
            )
        if tgt not in by_concept_main:
            return f"Error: '{tgt}' is not in stored main concepts."
        from gotham.domain.concepts.line_match import (
            are_incompatible_concepts,
            is_distinct_official_tags,
        )

        src_lbl = (by_concept_main.get(src) or {}).get("label")
        tgt_lbl = (by_concept_main.get(tgt) or {}).get("label")
        conflict = are_incompatible_concepts(src, tgt, src_lbl, tgt_lbl)
        if conflict:
            return (
                f"Error: '{src}' and '{tgt}' are incompatible financial concepts "
                f"({conflict}) and must NOT be merged."
            )
        eff_verifier = verifier_llm
        if eff_verifier is None and chat_llm is None:
            try:
                from gotham.application.normalization.runtime import runtime

                eff_verifier = runtime().build_llm(format_json=True)
            except Exception:
                eff_verifier = None
        if is_distinct_official_tags(src, tgt) and eff_verifier is not None:
            from gotham.application.normalization.concept_equivalence import (
                verify_concept_equivalence,
            )

            approved, verdict = verify_concept_equivalence(
                eff_verifier,
                statement_type=statement_type,
                incoming_concept=src,
                incoming_label=src_lbl,
                stored_concept=tgt,
                stored_label=tgt_lbl,
            )
            if not approved:
                return (
                    f"Error: '{src}' and '{tgt}' are distinct official taxonomy "
                    f"concepts rejected by equivalence verifier ({verdict})."
                )
        proposal["merges"][src] = tgt
        return f"OK — will merge '{src}' into '{tgt}'."

    stored_main = [d.get("concept") for d in main_docs if d.get("concept")]

    def _finalize_check(_parsed: dict) -> Optional[str]:
        if not proposal["rows"]:
            return "Call propose_hierarchy(rows_json, dims_json) before finalizing."
        problems = validate_fix_proposal(
            stored_main, proposal["rows"], proposal["merges"]
        )
        if problems:
            return (
                "Invalid proposal, nothing was written: "
                + "; ".join(problems[:12])
                + ". Call propose_hierarchy again with every stored concept placed once."
            )
        return None

    accession = _latest_accession_for(db, cadence, cik, statement_type)
    html_tools = build_html_table_tools(
        accession_number=accession,
        ticker=ticker,
        html_dir=html_dir,
    )
    tools = [
        Tool.from_function(
            func=propose_hierarchy,
            name="propose_hierarchy",
            description="Submit the full corrected hierarchy (rows_json, dims_json) with parent and position for every stored concept.",
        ),
        Tool.from_function(
            func=decide_mapping,
            name="decide_mapping",
            description='Optionally merge a duplicate stored concept into another stored concept: {"concept": "...", "same_as": "..."}.',
        ),
    ] + list(html_tools)

    main_by_path = {str(d["path"]): d for d in main_docs if d.get("path")}
    all_by_path = {str(d["path"]): d for d in (*main_docs, *dim_docs) if d.get("path")}

    def _stored_parent_of(doc: dict[str, Any]) -> Optional[str]:
        if doc.get("dimension_concept"):
            owner = owner_row_of(doc, all_by_path)
            if owner and owner.get("concept"):
                return str(owner["concept"])
            if doc.get("concept_name"):
                return str(doc["concept_name"])
            return None
        p_path = parent_path_of(doc.get("path"))
        parent_row = main_by_path.get(p_path) if p_path else None
        return parent_row.get("concept") if parent_row else None

    main_lines = [
        f"  - {d.get('concept')} | label={d.get('label')!r} | current_parent={_stored_parent_of(d)} | abstract={bool(d.get('abstract'))} | order_key={d.get('order_key')}"
        for d in main_docs
    ]
    dim_lines = [
        f"  - {d.get('concept')} | label={d.get('label')!r} | parent_concept={_stored_parent_of(d)} | parent_header={d.get('parent_header')} | segment_type={d.get('segment_type')}"
        for d in dim_docs
    ]

    task = (
        f"FIX STORED HIERARCHY for {statement_type} ({cadence}) of {ticker} (CIK {cik}).\n"
        f"Latest filing accession: {accession or 'unknown'}.\n\n"
        f"Stored main/header concepts ({len(main_docs)}):\n"
        + "\n".join(main_lines)
        + "\n\n"
        f"Stored dimensional concepts ({len(dim_docs)}):\n"
        + ("\n".join(dim_lines) if dim_lines else "  (none)")
        + "\n\n"
        f"Instructions:\n"
        f"1. Call list_html_tables(statement_hint={statement_type!r}) and read_html_table(...) to inspect the human-visible SEC .htm table.\n"
        f"2. Call propose_hierarchy(rows_json, dims_json) placing EVERY stored concept in exact top-down SEC HTML order with accurate parent-child nesting.\n"
        f"   - Do NOT nest a single child under a redundant parent header (only group when a parent genuinely has 2+ children in the statement, or matches the SEC HTML indentation).\n"
        f"   - On Income Statement, keep Revenue, Cost of goods sold, Gross Profit, SG&A (if alone), Operating Income, EBT, Tax, and Net Income at root level.\n"
        f"3. Include EVERY dimensional concept listed above in dims_json. A new custom: heading groups dimensional members only, never main lines.\n"
        f'4. Call finalize_hierarchy({{"status": "done"}}).'
    )

    run_agent_loop(
        AGENTIC_HIERARCHY_SYSTEM_PROMPT,
        task,
        tools,
        ticker=ticker or cik,
        finalize_name="finalize_hierarchy",
        finalize_description='Call once propose_hierarchy has been recorded. Pass {"status": "done"}.',
        chat_llm=chat_llm,
        max_steps=6,
        role="hierarchy",
        finalize_validator=_finalize_check,
    )

    result: dict[str, Any] = {
        "updated": 0,
        "merged": 0,
        "skipped": False,
        "dry_run": not apply,
        "applied": False,
        "changes": [],
    }
    if not proposal["rows"]:
        return {**result, "error": "no proposal"}
    problems = validate_fix_proposal(stored_main, proposal["rows"], proposal["merges"])
    if problems:
        logger.warning(
            "fix-hierarchy %s %s/%s: proposal rejected: %s",
            ticker,
            cadence,
            statement_type,
            "; ".join(problems),
        )
        return {**result, "error": "invalid proposal: " + "; ".join(problems)}

    # ── Plan every change (read only) ───────────────────────────────────
    left_over: set[Any] = set()
    merge_plan: list[dict[str, Any]] = []
    touched_values: list[dict[str, Any]] = []
    for src_c, tgt_c in proposal["merges"].items():
        src_doc = by_concept_main.get(src_c)
        tgt_doc = by_concept_main.get(tgt_c)
        if not src_doc or not tgt_doc:
            continue
        moves, deletes = [], []
        for sv in vcol.find({"cik": cik, "concept_id": src_doc["_id"]}):
            touched_values.append(sv)
            rp = sv.get("reporting_period") or {}
            dup_q: dict[str, Any] = {
                "cik": cik,
                "concept_id": tgt_doc["_id"],
                "dimension_value": bool(sv.get("dimension_value", False)),
                "reporting_period.fiscal_year": rp.get("fiscal_year"),
            }
            if rp.get("quarter") is not None:
                dup_q["reporting_period.quarter"] = rp.get("quarter")
            (deletes if vcol.find_one(dup_q) else moves).append(sv["_id"])
        merge_plan.append(
            {
                "source": src_doc,
                "target": tgt_doc,
                "move_values": moves,
                "delete_values": deletes,
            }
        )

    mat_rows, mat_dims = _materialize(proposal["rows"], proposal["dims"] or [], {})
    id_by_concept = {
        d.get("concept"): d["_id"]
        for d in main_docs
        if d.get("concept") not in proposal["merges"]
    }
    doc_by_id = {d["_id"]: d for d in stored}
    new_headers: list[dict[str, Any]] = []
    for mr in mat_rows:
        name = str(mr.get("concept") or "")
        if not name.startswith("custom:") or name in id_by_concept:
            continue
        id_by_concept[name] = ObjectId()
        new_headers.append(
            {
                "_id": id_by_concept[name],
                "cik": cik,
                "statement_type": statement_type,
                "concept": name,
                "label": mr.get("label") or name.split(":")[-1],
                "form_type": main_docs[0].get("form_type"),
                "abstract": True,
                "hide": False,
                "dimension_concept": False,
            }
        )

    updates: list[tuple[Any, dict[str, Any]]] = []
    for mr in mat_rows:
        c_name = mr.get("concept")
        cid = id_by_concept.get(c_name)
        if not cid:
            continue
        updates.append(
            (
                cid,
                {
                    "path": mr.get("path"),
                    "order_key": mr.get("order_key"),
                    "level": mr.get("level", 0),
                    "hierarchy_level": mr.get("level", 0),
                },
            )
        )

    dim_by_key = {(_stored_parent_of(d), d.get("concept")): d for d in dim_docs}
    for md in mat_dims:
        c_name = md.get("concept")
        p_name = md.get("parent_concept") or md.get("parent")
        d_doc = dim_by_key.get((p_name, c_name))
        if not d_doc:
            continue
        dim_update: dict[str, Any] = {
            "path": md.get("path"),
            "order_key": md.get("order_key"),
            "parent_header": md.get("parent_header"),
            "level": md.get("level", 1),
            "hierarchy_level": md.get("level", 1),
        }
        updates.append((d_doc["_id"], dim_update))

    changes: list[dict[str, Any]] = [
        {
            "merge": m["source"].get("concept"),
            "into": m["target"].get("concept"),
            "values_moved": len(m["move_values"]),
            "values_deleted": len(m["delete_values"]),
        }
        for m in merge_plan
    ]
    for cid, new in updates:
        old = doc_by_id.get(cid) or {}
        changes.append(
            {
                "concept": old.get("concept"),
                "before": {k: old.get(k) for k in new},
                "after": new,
            }
        )
    # a row the proposal left out must not end up sharing a slot with one it moved
    moved = {cid for cid, _ in updates} | {m["source"]["_id"] for m in merge_plan}
    taken = {new["path"] for _, new in updates}
    rows_after = [new for _, new in updates] + [
        d for d in stored if d["_id"] not in moved
    ]
    for doc in stored:
        if doc["_id"] in moved or doc.get("path") not in taken:
            continue
        slot = place(dict(doc), rows_after)
        new = {"path": slot["path"], "order_key": slot["order_key"]}
        rows_after.append(new)
        updates.append((doc["_id"], new))
        changes.append(
            {
                "concept": doc.get("concept"),
                "before": {k: doc.get(k) for k in new},
                "after": new,
            }
        )
        left_over.add(doc["_id"])

    result.update(updated=len(updates), merged=len(merge_plan), changes=changes)
    result["added"] = len(new_headers)
    if not apply:
        return result

    # ── Back up, then write ─────────────────────────────────────────────
    backup_id = ObjectId()
    db[BACKUP_COLLECTION].insert_one(
        {
            "_id": backup_id,
            "created_at": datetime.now(timezone.utc),
            "cik": cik,
            "cadence": cadence,
            "statement_type": statement_type,
            "concepts": stored,
            "values": touched_values,
            "added_concept_ids": [h["_id"] for h in new_headers],
        }
    )
    smap = load_survivor_map(db, cik)
    for m in merge_plan:
        src_doc, tgt_doc = m["source"], m["target"]
        for vid in m["delete_values"]:
            vcol.delete_one({"_id": vid})
        for vid in m["move_values"]:
            vcol.update_one({"_id": vid}, {"$set": {"concept_id": tgt_doc["_id"]}})
        extra_tags: list[Optional[str]] = [
            tgt_doc.get("concept"),
            src_doc.get("concept"),
        ]
        src_lid = src_doc.get("line_id")
        tgt_lid = tgt_doc.get("line_id")
        if src_lid and tgt_lid and str(src_lid) != str(tgt_lid):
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
                smap[str(src_lid)] = surv_tgt
        record_row_concepts(ccol, tgt_doc, *extra_tags)
        ccol.delete_one({"_id": src_doc["_id"]})
    placed = {cid: new for cid, new in updates}
    for header in new_headers:  # inserted complete: never without a placement
        ccol.insert_one({**header, **placed.pop(header["_id"])})
    for cid, new in placed.items():
        if cid in left_over:  # still a default: only its slot moved
            ccol.update_one({"_id": cid}, {"$set": new})
            continue
        ccol.update_one(
            {"_id": cid},
            {
                "$set": new,
                "$unset": {"default_placement": ""},
            },
        )
    result.update(applied=True, backup_id=backup_id)
    return result
