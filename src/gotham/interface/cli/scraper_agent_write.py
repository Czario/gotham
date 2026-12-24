"""``SECDataScraperApp``: writing prepared statements through the filing agent (D-145)."""

import copy
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping

from gotham.domain.errors import HIERARCHY_CHANGED
from gotham.interface.cli.scraper_base import ScraperMixinBase, logger


def agent_outcome(final_state: dict) -> dict:
    """Why a filing-agent run did not save: status, failing step, decision,
    reason. A failed step's own error comes before the decision's reason: a
    step after decide (e.g. persist) can fail a run that decide approved."""
    decision = final_state.get("decision") or {}
    issues = final_state.get("_issues") or []
    error = final_state.get("error")
    if final_state.get("status") == "failed" and error:
        reason = error
    else:
        reason = decision.get("reason") or error
    return {
        "status": final_state.get("status"),
        "step": issues[-1].get("node") if issues else None,
        "action": decision.get("action"),
        "decided_by": decision.get("decided_by"),
        "reason": reason,
    }


#: tries of one filing whose stored rows another program changed meanwhile (D-253)
_SAVE_TRIES = 3


def _run_filing_graph(graph: Any, agent_state: Mapping[str, Any]) -> Dict:
    """Run the filing graph, and again when another program changed the stored rows
    between its plan and its save: nothing was written, and a new run plans from the
    rows as they are now."""
    pristine = copy.deepcopy(agent_state.get("statement_docs"))
    final_state: Dict = graph.invoke(dict(agent_state))
    for again in range(2, _SAVE_TRIES + 1):
        if final_state.get("status") != "failed" or HIERARCHY_CHANGED not in str(
            final_state.get("error") or ""
        ):
            break
        logger.warning(
            "%s: the stored rows changed during the save; planning again (try %d of %d)",
            agent_state.get("accession_number"),
            again,
            _SAVE_TRIES,
        )
        docs = copy.deepcopy(pristine)
        final_state = graph.invoke({**agent_state, "statement_docs": docs})
    return final_state


def _delete_is_quarter_scoped(
    app, cik: str, filing_info: Dict, reporting_period: Dict
) -> bool:
    """Return True when the reload delete targets only this single quarter."""
    from gotham.domain.periods.fiscal import cumulative_cashflow_quarter

    form_type = filing_info.get("form", filing_info.get("form_type", ""))
    quarter = cumulative_cashflow_quarter("cashflow", form_type, reporting_period)
    fiscal_year = reporting_period.get("fiscal_year")
    if not quarter or not isinstance(fiscal_year, int):
        return False
    try:
        delete_filter = app._build_reload_filter(cik, filing_info, form_type)
    except Exception:  # noqa: BLE001 - unknown scope: keep the guard
        return False
    return bool(
        delete_filter
        and delete_filter.get("reporting_period.fiscal_year") == fiscal_year
        and delete_filter.get("reporting_period.quarter") == quarter
    )


class AgentWriteMixin(ScraperMixinBase):
    """Mixin of ``SECDataScraperApp``: writing prepared statements through the filing agent."""

    def _write_through_filing_agent(
        self,
        cik: str,
        accession_number: str,
        filing_id,
        filing_info: Dict,
        statements_data: Dict,
        prepared_statements: List,
    ) -> int:
        """Run the filing agent, the sole statement writer; return the number
        of statements it persisted (0 if it skipped or failed)."""
        form_type = filing_info.get("form", filing_info.get("form_type", "filing"))
        reporting_period = statements_data.get("reporting_period", {})
        company_doc = self.current_company_doc or {}
        filing_doc_for_norm = {
            "_id": filing_id,
            "form_type": filing_info.get(
                "form", filing_info.get("form_type", "UNKNOWN")
            ),
            "accession_number": accession_number,
            "filing_date": filing_info.get("filingDate")
            or filing_info.get("filing_date")
            or filing_info.get("reportDate"),
        }

        self._last_agent_outcome = None
        try:
            # P4: hand every prepared statement to the graph. The graph
            # performs pure normalization → validation/review/repair →
            # the sole persist node. No statement write occurs in this
            # scraper method anymore.
            from gotham.application.filings.state import new_state

            self.progress.set_status("running filing agent...")
            filing_date = filing_info.get("filingDate", filing_info.get("reportDate"))
            agent_state = new_state(
                cik=cik,
                ticker=self.sec_client.get_ticker_from_cik(cik) or str(cik),
                company_name=(company_doc or {}).get("name", str(cik)),
                form_type=form_type,
                accession_number=accession_number,
                statement_docs=[doc for _, doc in prepared_statements],
                filing_doc=filing_doc_for_norm,
                company_doc=company_doc,
                filing_date=filing_date,
                sec_client=self.sec_client,
                no_new_concept=getattr(self, "no_new_concept", False),
                enable_revisions=getattr(self, "enable_revisions", True),
            )
            agent_state["reporting_period"] = reporting_period
            self._attach_sec_presentation(
                agent_state, accession_number, statements_data, prepared_statements
            )
            self._apply_replacement_policy(
                agent_state, cik, accession_number, filing_info, prepared_statements
            )

            post_write_accumulated = False

            def _on_post_write(bundles_written, skipped_types):
                nonlocal post_write_accumulated
                post_write_accumulated = True
                by_type = {
                    getattr(b, "statement_type", None): b
                    for b in (bundles_written or [])
                    if getattr(b, "statement_type", None)
                }
                skipped_set = set(skipped_types or [])
                for st_type, st_doc in prepared_statements:
                    if st_type in skipped_set:
                        continue
                    b_obj = by_type.get(st_type)
                    if b_obj is not None and isinstance(
                        getattr(b_obj, "concepts", None), list
                    ):
                        st_doc = dict(st_doc)
                        st_doc["data"] = b_obj.concepts
                    self._accumulate_for_quarterly(cik, st_doc, filing_doc_for_norm)

            agent_state["post_write_hook"] = _on_post_write
            from gotham.harness.tracing.hooks import set_detail_callback

            set_detail_callback(
                # Agent notes go to the filing bar's step, not the company bar.
                getattr(getattr(self, "_presenter", None), "detail_callback", None)
            )
            try:
                final_state = _run_filing_graph(
                    self._build_filing_agent_graph(), agent_state
                )
            finally:
                set_detail_callback(None)

            if final_state.get("status") != "saved":
                from gotham.domain.filings.validation.findings import (
                    blocking_findings as _blocking_findings,
                )

                # The agent is the writer: a non-saved outcome is either a
                # deliberate decision (skip) or a genuine failure.  Record
                # the real reason so the caller never reports a validation
                # skip as an XBRL parse error.
                decision = final_state.get("decision") or {}
                self._last_agent_outcome = {
                    **agent_outcome(final_state),
                    "blocking_findings": len(
                        _blocking_findings(final_state.get("findings") or [])
                    ),
                }
                logger.warning(
                    "⚠️  Filing agent did not persist %s: status=%s decision=%s (%s)",
                    accession_number,
                    final_state.get("status"),
                    decision.get("action") or "n/a",
                    self._last_agent_outcome["reason"] or "no reason recorded",
                )
                return 0

            receipt = final_state.get("persist_receipt") or {}
            written = int(receipt.get("statements_written", len(prepared_statements)))
            self._accumulate_persisted(
                cik,
                final_state,
                prepared_statements,
                filing_doc_for_norm,
                reporting_period,
                accumulate=not post_write_accumulated,
            )
            return written
        except Exception as agent_err:
            self._last_agent_outcome = {
                "status": "failed",
                "reason": f"{type(agent_err).__name__}: {agent_err}",
            }
            logger.warning(
                f"⚠️  Filing agent failed for {accession_number}: {agent_err}",
                exc_info=True,
            )
            return 0

    def _attach_sec_presentation(
        self,
        agent_state,
        accession_number: str,
        statements_data: Dict,
        prepared_statements: List,
    ) -> None:
        """Best effort: the filing HTML and the SEC presentation snapshot."""
        try:
            from gotham.infrastructure.xbrl.presentation import (
                build_sec_presentation_snapshot,
            )
            from gotham.infrastructure.documents.mda import (
                find_local_html,
                read_html_file,
            )

            _html_base = (
                self.html_download_path
                or os.getenv("SEC_HTML_DOWNLOAD_PATH")
                or str(Path.home() / "sec_html_filings")
            )
            _html_file = find_local_html(
                str(accession_number or ""),
                ticker=agent_state.get("ticker") or "",
                html_dir=_html_base,
            )
            if _html_file:
                _html_text = read_html_file(_html_file, max_bytes=None)
                if not _html_text:
                    raise ValueError(f"Could not read cached filing HTML: {_html_file}")
            else:
                _html_text = statements_data.get("html_content")
            if not _html_text and accession_number:
                _path = self._ensure_filing_html(
                    str(agent_state.get("cik") or ""),
                    accession_number,
                    statements_data.get("filing_info") or {},
                )
                if _path:
                    _html_text = read_html_file(_path, max_bytes=None)
            if _html_text:
                agent_state["html_text"] = _html_text
            if self.html_download_path:
                agent_state["html_dir"] = self.html_download_path
            agent_state["sec_presentation"] = build_sec_presentation_snapshot(
                extracted_xbrl=statements_data.get("arelle_data") or statements_data,
                statement_docs=[doc for _, doc in prepared_statements],
                html_text=_html_text,
            )
        except Exception as _sec_pres_err:
            logger.debug(
                f"Could not build sec_presentation snapshot for {accession_number}: {_sec_pres_err}"
            )

    def _apply_replacement_policy(
        self,
        agent_state,
        cik: str,
        accession_number: str,
        filing_info: Dict,
        prepared_statements: List,
    ) -> None:
        """Whether this write merges, replaces, or deletes first."""
        form_type = filing_info.get("form", filing_info.get("form_type", "filing"))
        reporting_period = (agent_state.get("reporting_period")) or {}
        is_20f_amendment = (
            str(form_type).upper() == "20-F/A"
            and str(reporting_period.get("period_type") or "").lower() == "annual"
        )
        complete_20f_amendment = (
            is_20f_amendment
            and self._has_complete_annual_statement_set(prepared_statements)
        )
        if complete_20f_amendment and (
            getattr(self, "replace", False)
            or not getattr(self, "enable_revisions", True)
        ):
            # Hard replacement only when --replace is explicitly requested
            # or revision tracking is disabled; otherwise revision-aware
            # persistence merges in-place so original 20-F as_reported survives.
            agent_state["pre_write_hook"] = lambda c=cik, f=filing_info: (
                self._delete_reload_data(c, f, force=True)
            )
            agent_state["replace_existing"] = True
        elif is_20f_amendment:
            # A partial amendment may still correct reported facts.
            # Merge/replace matching concepts, but never erase the
            # original annual set when one or more core statements are
            # absent.
            logger.warning(
                "20-F/A %s has an incomplete annual statement set; "
                "merging matching facts without deleting existing FY data",
                accession_number,
            )
            agent_state["replace_existing"] = True
        elif getattr(self, "reload", False):
            # Deferred reload: only delete if the agent writes, and
            # replace (not skip) rows that survive the delete.
            is_destructive = bool(getattr(self, "replace", True))
            ytd_kept = False
            exclude_cf = False
            if is_destructive:
                ytd_kept = self._year_to_date_inputs_kept(
                    cik, filing_info, reporting_period
                )
                from gotham.domain.periods.fiscal import cumulative_cashflow_quarter

                has_ytd_cf = any(
                    cumulative_cashflow_quarter(
                        st_type,
                        filing_info.get("form", filing_info.get("form_type", "")),
                        reporting_period,
                    )
                    for st_type, _ in prepared_statements
                )
                has_non_cf = any(
                    st_type not in ("cashflow", "cash_flow")
                    for st_type, _ in prepared_statements
                )
                if (
                    has_ytd_cf
                    and has_non_cf
                    and not ytd_kept
                    and not getattr(self, "target_statement", None)
                    and _delete_is_quarter_scoped(
                        self, cik, filing_info, reporting_period
                    )
                ):
                    exclude_cf = True
            if exclude_cf:
                agent_state["pre_write_hook"] = lambda c=cik, f=filing_info: (
                    self._delete_reload_data(
                        c, f, exclude_statements=("cashflow", "cash_flow")
                    )
                )
                agent_state["year_to_date_inputs_kept"] = True
            else:
                agent_state["pre_write_hook"] = lambda c=cik, f=filing_info: (
                    self._delete_reload_data(c, f)
                )
                if is_destructive:
                    agent_state["year_to_date_inputs_kept"] = ytd_kept
            agent_state["pre_write_is_destructive"] = is_destructive
            agent_state["replace_existing"] = True

    def _year_to_date_inputs_kept(
        self, cik: str, filing_info: Dict, reporting_period: Dict
    ) -> bool:
        """Whether a replace of this Q2/Q3 10-Q keeps what its cash flow quarter
        is derived from: the delete is scoped to this quarter alone and every
        earlier quarter of the fiscal year has stored cash flow rows that all
        carry SEC gate evidence (D6), so the quarter is written back."""
        from gotham.domain.periods.fiscal import cumulative_cashflow_quarter

        form_type = filing_info.get("form", filing_info.get("form_type", ""))
        quarter = cumulative_cashflow_quarter("cashflow", form_type, reporting_period)
        fiscal_year = reporting_period.get("fiscal_year")
        cv_col = getattr(self, "_cv_quarterly_col", None)
        if (
            not quarter
            or cv_col is None
            or not _delete_is_quarter_scoped(self, cik, filing_info, reporting_period)
        ):
            return False

        try:
            for prior in range(1, quarter):
                rows = list(
                    cv_col.find(
                        {
                            "cik": cik,
                            "statement_type": {"$in": ["cashflow", "cash_flow"]},
                            "reporting_period.fiscal_year": fiscal_year,
                            "reporting_period.quarter": prior,
                            "dimension_value": {"$ne": True},
                        },
                        projection={"sec_html_sign": 1, "derived": 1},
                    )
                )
                # an earlier quarter with no rows means the delete loses it
                if not rows:
                    return False
        except Exception:  # noqa: BLE001 - cannot tell: keep the guard
            return False
        return True

    def _accumulate_persisted(
        self,
        cik: str,
        final_state,
        prepared_statements: List,
        filing_doc_for_norm: Dict,
        reporting_period: Dict,
        *,
        accumulate: bool,
    ) -> None:
        """Feed persisted statements to the quarterly pass (unless the post-write
        hook already did) and log them."""
        receipt = final_state.get("persist_receipt") or {}
        # Accumulate only after the agent confirms the statements were
        # persisted; the quarterly pass must never consume rejected
        # bundles, and should use the post-agent bundle concepts (with
        # sign fixes and concept promotions applied) when available.
        persisted_bundles_by_type = {
            getattr(b, "statement_type", None): b
            for b in (final_state.get("bundles") or [])
            if getattr(b, "statement_type", None)
        }
        skipped_stmt_types = set(receipt.get("statements_skipped") or [])
        for statement_type, statement_doc in prepared_statements:
            if statement_type in skipped_stmt_types:
                continue
            if accumulate:
                bundle = persisted_bundles_by_type.get(statement_type)
                if bundle is not None and isinstance(
                    getattr(bundle, "concepts", None), list
                ):
                    statement_doc = dict(statement_doc)
                    statement_doc["data"] = bundle.concepts
                self._accumulate_for_quarterly(cik, statement_doc, filing_doc_for_norm)
            self._log_period_information(statement_type, reporting_period)
            logger.info(
                f"✅ Agent persisted {statement_type} statement into normalize_data"
            )
