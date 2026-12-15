"""Persist node — the ONLY writer in the filings-agent graph.

It no longer decides *whether* to write.  The ``decide`` node produces an
explicit ``WriteDecision`` (see :mod:`filings_agent.decision`) and this node
executes it literally:

* ``skip``         → nothing is written for the filing,
* ``write``        → every permitted statement is written,
* ``write_partial``→ only the decided statements, with the decided concepts
                     excluded before writing.

If no decision is present on the state (e.g. the node is driven directly), the
deterministic policy is applied so behaviour is always defined and never an
implicit write.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any, Callable

from gotham.application.company_lock import run_locked
from gotham.domain.periods.fiscal import cumulative_cashflow_quarter
from gotham.domain.concepts.hierarchy_version import (
    describe_changes,
    fingerprint_rows,
    statement_key,
)
from gotham.domain.errors import StoredHierarchyChangedError
from gotham.harness.tracing.hooks import report_call, report_source
from gotham.domain.filings.validation.findings import blocking_findings
from gotham.application.filings.runtime import settings
from gotham.application.sec_sources import sec_sources
from gotham.domain.errors import SignVerificationError

logger = logging.getLogger(__name__)

#: Above this share of values withheld by the SEC HTML gate, persist logs at
#: ERROR instead of WARNING (SH-3, D-79).
WITHHELD_RATIO_ERROR = 0.5


def _drop_concepts(bundle: Any, drops: set[str]) -> None:
    """Remove excluded concepts from every in-memory view of the bundle."""
    for attr in ("concepts", "values", "source_items"):
        items = getattr(bundle, attr, None)
        if isinstance(items, list):
            setattr(
                bundle,
                attr,
                [
                    item
                    for item in items
                    if not (isinstance(item, dict) and item.get("concept") in drops)
                ],
            )


def _allows(plan: dict, statement_type: Any) -> bool:
    return statement_type in set(plan.get("statements") or [])


def _persist_unlocked(
    norm_service: Any, enforce_allowed_types: bool, state: dict
) -> dict:
    """The persist step itself; ``persist_node`` runs it under the company lock."""
    from gotham.domain.filings.decision import ACTION_SKIP, policy_decision

    bundles = state.get("bundles") or []
    plan = state.get("write_plan")
    if not isinstance(plan, dict):
        # No decide node in this graph: derive the policy decision so the
        # write is always explicit and ceiling-respecting.
        plan = policy_decision(
            bundles,
            state.get("findings") or [],
            strict_accuracy=settings().STRICT_ACCURACY,
        ).to_dict()

    if plan.get("action") == ACTION_SKIP or not plan.get("statements"):
        reason = str(plan.get("reason") or "no write decision permitted")
        report_call(f"  [persist]  skipping — {reason[:90]}")
        logger.info("persist: skipped %s — %s", state.get("accession_number"), reason)
        return {
            **state,
            "status": "skipped",
            "error": None,
            "persist_receipt": {
                "statements_written": 0,
                "statements_total": len(bundles),
                "statements_skipped": [
                    getattr(b, "statement_type", None) for b in bundles
                ],
                "cik": state.get("cik"),
                "accession_number": state.get("accession_number"),
                "blocking_findings": len(
                    blocking_findings(state.get("findings") or [])
                ),
                "action": plan.get("action"),
                "decided_by": plan.get("decided_by"),
                "decision_reason": reason,
            },
        }

    written = 0
    skipped_statements: list[Any] = []
    write_errors: list[dict] = []
    revisions_recorded: list[dict] = []
    changed_years: set[int] = set()

    keep_unverified = bool(getattr(settings(), "SAVE_UNVERIFIED_VALUES", False))
    try:
        verifier = sec_sources().sign_verifier(
            state.get("html_text"),
            cik=state.get("cik"),
            accession_number=state.get("accession_number"),
        )
    except SignVerificationError as exc:
        html_missing = not (
            isinstance(state.get("html_text"), str) and state["html_text"].strip()
        )
        if html_missing:
            # EDGAR always serves the filing page, so a missing one is a failed
            # download: nothing is saved and a rerun retries it.
            msg = "the filing HTML could not be downloaded - run again to retry"
            logger.error("persist: %s: %s", state.get("accession_number"), msg)
            report_source(
                f"{state.get('accession_number')}: {msg}; filing not saved",
                level=logging.ERROR,
            )
            return {**state, "status": "failed", "error": msg}
        if not keep_unverified:
            logger.error("persist: refusing to write without SEC HTML: %s", exc)
            return {**state, "status": "failed", "error": str(exc)}
        # D-170: nothing can be checked; every value is saved as unverified
        report_source(
            f"{state.get('accession_number')}: no usable filing HTML to check "
            f"values against ({exc}) - every value is saved unverified",
            level=logging.WARNING,
        )
        verifier = sec_sources().unavailable_verifier(str(exc))
    for bundle in bundles:
        statement_type = getattr(bundle, "statement_type", None)
        if not _allows(plan, statement_type):
            continue
        drops = set((plan.get("drop_concepts") or {}).get(statement_type) or [])
        if drops:
            _drop_concepts(bundle, drops)
            logger.info(
                "persist: excluded %d concept(s) from %s: %s",
                len(drops),
                statement_type,
                sorted(drops),
            )
    sign_results = [
        sec_sources().verify_statement_bundle(
            bundle, verifier, keep_unverified=keep_unverified
        )
        for bundle in bundles
        if _allows(plan, getattr(bundle, "statement_type", None))
    ]
    unverified = [
        entry for result in sign_results for entry in result.get("unverified") or []
    ]
    withheld = [entry for result in sign_results for entry in result["withheld"]]
    primary_withheld = [
        entry
        for result in sign_results
        for entry in result.get("primary_withheld", result["withheld"])
    ]
    verified = sum(result["verified"] for result in sign_results)
    checked = verified + len(withheld) + len(unverified)
    if unverified:
        logger.warning(
            "persist: saving %d of %d values unverified (no matching SEC cell): %s",
            len(unverified),
            checked,
            unverified[:10],
        )
    # SH-3 (D-79): report the share withheld; most of a filing withheld
    # usually means the gate itself is broken (browser, cached HTML).
    withheld_ratio = round(len(withheld) / checked, 4) if checked else 0.0
    if withheld:
        logger.log(
            logging.ERROR if withheld_ratio > WITHHELD_RATIO_ERROR else logging.WARNING,
            "persist: withholding %d of %d values (%.0f%%) without verified "
            "SEC cells: %s",
            len(withheld),
            checked,
            withheld_ratio * 100,
            withheld[:10],
        )
    report_source(
        f"{state.get('accession_number')}: values checked against the filing - "
        f"{verified} verified, {len(unverified)} saved unverified, "
        f"{len(withheld)} withheld",
        level=logging.WARNING if (unverified or withheld) else logging.INFO,
    )
    if not verified and not unverified:
        return {
            **state,
            "status": "failed",
            "error": "No value has a verified SEC HTML cell",
            "sec_sign_verification": {
                "verified": 0,
                "withheld": withheld,
                "withheld_ratio": withheld_ratio,
            },
        }
    # a destructive replace cannot rely on year-to-date totals: the quarter may
    # not be derivable once the stored values are gone. The caller says when
    # the delete keeps every earlier quarter the derivation needs.
    year_to_date = not state.get("year_to_date_inputs_kept") and any(
        cumulative_cashflow_quarter(
            getattr(b, "statement_type", None),
            getattr(b, "form_type", None),
            getattr(b, "reporting_period", None),
        )
        for b in bundles
        if _allows(plan, getattr(b, "statement_type", None))
    )
    if (
        (primary_withheld or year_to_date)
        and callable(state.get("pre_write_hook"))
        and state.get("pre_write_is_destructive", True)
    ):
        return {
            **state,
            "status": "failed",
            "error": "Cannot run a pre-write replacement while SEC cell verification is incomplete",
            "sec_sign_verification": {
                "verified": verified,
                "withheld": withheld,
                "withheld_ratio": withheld_ratio,
            },
        }
    state = {
        **state,
        "sec_sign_verification": {
            "verified": verified,
            "withheld": withheld,
            "withheld_ratio": withheld_ratio,
            "unverified": unverified,
        },
    }

    # A write is now certain: run the deferred pre-write step (the scraper
    # uses this for the --reload delete, so a skip can never delete data).
    pre_write_hook = state.get("pre_write_hook")
    if callable(pre_write_hook):
        try:
            pre_write_hook()
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "pre-write step failed; writing nothing: %s", exc, exc_info=True
            )
            return {
                **state,
                "status": "failed",
                "error": f"pre-write step failed: {exc}",
            }

    report_call(
        f"  [persist]  writing {plan.get('statements')} "
        f"({plan.get('action')} by {plan.get('decided_by')})"
    )

    no_new_concept = bool(state.get("no_new_concept"))
    enable_revisions = state.get("enable_revisions", True) is not False
    only_if_revised = bool(state.get("only_if_revised"))
    # Newest-period concept promotion.  The resolve node decided that an
    # incoming tag is EQUIVALENT to a stored concept AND belongs to a newer
    # period; execute the merge here, before the write, so the bundle is
    # persisted under the promoted (winning) concept.  Values are only
    # repointed — never deleted — and the losing concept row is deleted.
    # Scoped to this filing's form type (10-K and 10-Q never cross).
    # Disabled under --no-new-concept so stored concepts stay untouched.
    promotions = [] if no_new_concept else (state.get("concept_promotions") or [])
    promotion_receipts: list[dict] = []
    if promotions:
        report_call(
            f"  [persist]  applying {len(promotions)} newest-period concept promotion(s)"
        )
    for promo in promotions:
        if not _allows(plan, promo.get("statement_type")):
            continue
        apply_promotion = getattr(norm_service, "promote_concept", None)
        if not callable(apply_promotion):
            continue
        try:
            receipt = apply_promotion(
                promo.get("cik") or state.get("cik"),
                promo.get("statement_type"),
                promo.get("form_type"),
                promo.get("from_concept"),
                promo.get("to_concept"),
                children=promo.get("children"),
            )
            promotion_receipts.append(receipt)
            report_call(
                f"  [persist]  ⇄ promoted {promo.get('from_concept')} → "
                f"{promo.get('to_concept')} "
                f"({receipt.get('values_moved', 0)} value(s) moved, "
                f"old row deleted={receipt.get('deleted')})"
            )
        except Exception as exc:  # noqa: BLE001 — never lose the filing over a merge
            logger.error(
                "persist: concept promotion %s → %s failed: %s",
                promo.get("from_concept"),
                promo.get("to_concept"),
                exc,
                exc_info=True,
            )

    # Deletions the hierarchy step found (FA-2): only behind the gate,
    # scoped to the company, failures logged and reported, never hidden.
    deletion_receipts: list[dict] = []
    for item in state.get("pending_concept_deletions") or []:
        del_statement = item.get("statement_type")
        if not _allows(plan, del_statement):
            continue
        del_receipt: dict[str, Any] = {
            "statement_type": del_statement,
            "concepts": list(item.get("concepts") or []),
            "deleted": False,
            "error": None,
        }
        try:
            repo = norm_service._get_concept_repo_by_form_type(item.get("form_type"))
            repo.collection.delete_many(
                {
                    "_id": {"$in": list(item.get("ids") or [])},
                    "cik": item.get("cik") or state.get("cik"),
                }
            )
            del_receipt["deleted"] = True
            report_call(
                f"  [persist]  removed {len(del_receipt['concepts'])} "
                f"{item.get('reason') or 'polluted'} row(s) from {del_statement}"
            )
        except Exception as exc:  # noqa: BLE001 — reported, the write goes on
            del_receipt["error"] = f"{type(exc).__name__}: {exc}"
            logger.error(
                "persist: deleting %s from %s failed: %s",
                del_receipt["concepts"],
                del_statement,
                exc,
                exc_info=True,
            )
        deletion_receipts.append(del_receipt)

    for bundle in bundles:
        statement_type = getattr(bundle, "statement_type", None)
        if not _allows(plan, statement_type):
            skipped_statements.append(statement_type)
            continue

        concepts = getattr(bundle, "concepts", None)
        if isinstance(concepts, list) and not concepts:
            skipped_statements.append(statement_type)
            continue

        try:
            persist_kwargs: dict[str, Any] = {
                "enforce_allowed_types": enforce_allowed_types,
                "replace_existing": bool(state.get("replace_existing")),
            }
            try:
                sig = inspect.signature(norm_service.persist_statement_bundle)
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
                if no_new_concept and (
                    "allow_new_concepts" in sig.parameters or accepts_var_kw
                ):
                    persist_kwargs["allow_new_concepts"] = False
                if not enable_revisions and (
                    "enable_revisions" in sig.parameters or accepts_var_kw
                ):
                    persist_kwargs["enable_revisions"] = False
                if only_if_revised and (
                    "only_if_revised" in sig.parameters or accepts_var_kw
                ):
                    persist_kwargs["only_if_revised"] = True
                if "source_html" in sig.parameters or accepts_var_kw:
                    persist_kwargs["source_html"] = state.get("html_text")
            except (TypeError, ValueError):
                pass
            wrote = norm_service.persist_statement_bundle(
                bundle,
                **persist_kwargs,
            )
            for defect in getattr(norm_service, "last_write_failures", None) or []:
                write_errors.append({"statement_type": statement_type, **defect})
            for r_item in getattr(norm_service, "last_revisions", None) or []:
                revisions_recorded.append(r_item)
            changed = getattr(norm_service, "last_changed_years", None)
            if isinstance(changed, (set, frozenset)):
                changed_years |= changed
        except Exception as exc:  # noqa: BLE001 — a write defect must not block the filing
            logger.error(
                "persist: %s write raised; continuing with the other statements: %s",
                statement_type,
                exc,
                exc_info=True,
            )
            report_call(
                f"  [persist]  ! {statement_type} write failed — {str(exc)[:120]}"
            )
            write_errors.append(
                {
                    "statement_type": statement_type,
                    "stage": "statement",
                    "error": str(exc),
                }
            )
            wrote = False

        if wrote:
            written += 1
            report_call(
                f"  [persist]  ✓ {statement_type} written"
                + (
                    f" ({sum(1 for e in write_errors if e.get('statement_type') == statement_type)} row defect(s) skipped)"
                    if any(
                        e.get("statement_type") == statement_type for e in write_errors
                    )
                    else ""
                )
            )
        else:
            skipped_statements.append(statement_type)

    if write_errors:
        logger.error(
            "persist: %d non-fatal write defect(s) for %s: %s",
            len(write_errors),
            state.get("accession_number"),
            [e.get("concept") or e.get("statement_type") for e in write_errors][:10],
        )

    if written == 0:
        # Never block the filing on a write defect: report it and finish
        # cleanly (non-fatal skip).  With the per-item resilience above this
        # only happens on a total failure, which stays visible in the receipt.
        reason = (
            f"no statement written ({len(write_errors)} write error(s))"
            if write_errors
            else "no statement had anything to write"
        )
        report_call(f"  [persist]  ! {reason} — non-fatal")
        logger.error(
            "persist: %s for %s; write_errors=%s",
            reason,
            state.get("accession_number"),
            write_errors,
        )
        return {
            **state,
            "status": "skipped",
            "error": None,
            "persist_receipt": {
                "statements_written": 0,
                "statements_total": len(bundles),
                "statements_skipped": skipped_statements,
                "cik": state.get("cik"),
                "accession_number": state.get("accession_number"),
                "blocking_findings": len(
                    blocking_findings(state.get("findings") or [])
                ),
                "write_errors": write_errors,
                "concept_deletions": deletion_receipts,
                "action": plan.get("action"),
                "decided_by": plan.get("decided_by"),
                "decision_reason": plan.get("reason"),
            },
        }

    # Apply hierarchy repairs (re-pathing duplicate paths, moving non-relevant to path 555)
    hierarchy_plan = state.get("hierarchy_plan") or {}
    existing_updates = hierarchy_plan.get("existing_updates") or []
    if (
        not no_new_concept
        and existing_updates
        and hasattr(norm_service, "apply_hierarchy_updates")
    ):
        try:
            norm_service.apply_hierarchy_updates(existing_updates)
            logger.info(
                "persist: applied %d hierarchy update(s)", len(existing_updates)
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist: could not apply hierarchy updates: %s", exc)

    if not no_new_concept and hasattr(norm_service, "update_hierarchy_seed_metadata"):
        try:
            norm_service.update_hierarchy_seed_metadata(
                state.get("cik"), hierarchy_plan
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist: could not update hierarchy seed metadata: %s", exc)

    if revisions_recorded:
        report_call(
            f"  [revision]  ↻ {len(revisions_recorded)} revised value(s) recorded"
        )
    if revisions_recorded or changed_years:
        try:
            target_db = getattr(
                getattr(norm_service, "db_connection", None), "target_db", None
            )
            if target_db is not None and state.get("cik"):
                from gotham.application.xbrl_ingest.q4 import (
                    auto_calculate_q4_for_fiscal_year,
                )

                revised_fys = sorted(
                    {
                        int(r["fiscal_year"])
                        for r in revisions_recorded
                        if isinstance(r.get("fiscal_year"), int)
                    }
                    | changed_years
                )
                for r_fy in revised_fys:
                    auto_calculate_q4_for_fiscal_year(
                        target_db, str(state["cik"]), r_fy
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist: revised Q4 recalculation withheld: %s", exc)

    coverage_missing: list[Any] = []
    try:
        target_db = getattr(
            getattr(norm_service, "db_connection", None), "target_db", None
        )
        if target_db is not None and state.get("cik") and state.get("accession_number"):
            from gotham.application.filings.coverage import (
                coverage_lines,
                missing_for_filing,
            )

            _total, coverage_missing = missing_for_filing(
                target_db,
                str(state["cik"]),
                str(state["accession_number"]),
                statement_docs=state.get("statement_docs") or [],
            )
            for line in coverage_lines(_total, coverage_missing):
                report_call(f"  [coverage]  {line}")
    except Exception as exc:  # noqa: BLE001 - a report must not fail a load
        logger.warning("persist: breakdown coverage check skipped: %s", exc)

    post_write_hook = state.get("post_write_hook")
    if callable(post_write_hook):
        try:
            post_write_hook(bundles, skipped_statements)
        except Exception as exc:  # noqa: BLE001 — never fail persist over post-write hook
            logger.warning("persist: post-write hook failed: %s", exc, exc_info=True)

    logger.info(
        "persist: wrote %d/%d statement(s) for CIK %s %s (action=%s, by %s)",
        written,
        len(bundles),
        state.get("cik"),
        state.get("accession_number") or "",
        plan.get("action"),
        plan.get("decided_by"),
    )
    receipt = {
        "statements_written": written,
        "statements_total": len(bundles),
        "statements_skipped": skipped_statements,
        "cik": state.get("cik"),
        "accession_number": state.get("accession_number"),
        "blocking_findings": len(blocking_findings(state.get("findings") or [])),
        "dropped_concepts": plan.get("drop_concepts") or {},
        "promotions": promotion_receipts,
        "concept_deletions": deletion_receipts,
        "revisions_recorded": revisions_recorded,
        "write_errors": write_errors,
        "breakdowns_missing": len(coverage_missing),
        "action": plan.get("action"),
        "decided_by": plan.get("decided_by"),
        "decision_reason": plan.get("reason"),
    }
    out_state = {
        **state,
        "status": "saved",
        "persist_receipt": receipt,
    }
    return out_state


def _log_what_changed(state: dict, key: str, stored: list[dict]) -> None:
    """Say which rows differ, so the writer that changed them can be found."""
    before = (state.get("hierarchy_snapshots") or {}).get(key)
    if not isinstance(before, dict):
        return
    try:
        for line in describe_changes(before, stored):
            report_call(f"  [persist]  {key}: {line}")
            logger.warning("persist: %s stored rows %s", key, line)
    except Exception:  # noqa: BLE001 - a diagnostic must never fail a write
        logger.debug("persist: could not describe the changed rows", exc_info=True)


def _changed_statements(norm_service: Any, state: dict) -> list[str]:
    """Statements whose stored rows differ from what the hierarchy step read.

    Empty when the hierarchy step recorded nothing (graphs without it, or a
    degraded run). Called under the company lock, before any write (CONC-1b).
    """
    recorded = state.get("hierarchy_fingerprints")
    if not isinstance(recorded, dict) or not recorded:
        return []
    from gotham.application.filings.steps.hierarchy import _stored_rows_for

    changed: list[str] = []
    seen: set[str] = set()
    for bundle in state.get("bundles") or []:
        key = statement_key(
            getattr(bundle, "form_type", None),
            getattr(bundle, "statement_type", None),
        )
        if key in seen or key not in recorded:
            continue
        seen.add(key)
        stored = _stored_rows_for(norm_service, bundle)[0]
        if fingerprint_rows(stored) != recorded[key]:
            changed.append(key)
            _log_what_changed(state, key, stored)
    return changed


def _persist_checked(
    norm_service: Any, enforce_allowed_types: bool, state: dict
) -> dict:
    changed = _changed_statements(norm_service, state)
    if changed:
        exc = StoredHierarchyChangedError(changed)
        report_call(f"  [persist]  {exc}")
        logger.warning("persist: %s (%s)", exc, state.get("accession_number"))
        return {**state, "status": "failed", "error": str(exc)}
    return _persist_unlocked(norm_service, enforce_allowed_types, state)


def make_persist_node(
    norm_service: Any,
    *,
    enforce_allowed_types: bool = True,
) -> Callable[[dict], dict]:
    """Build the ``persist`` node bound to a normalization service."""

    def persist_node(state: dict) -> dict:
        # CONC-1a (D-102): one company's write phases never overlap.
        # CONC-1b (D-103): and the plan's stored rows are checked under the lock.
        return run_locked(
            state,
            lambda s: _persist_checked(norm_service, enforce_allowed_types, s),
            label="persist",
        )

    return persist_node
