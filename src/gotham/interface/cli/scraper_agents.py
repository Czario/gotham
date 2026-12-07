"""``SECDataScraperApp``: building and running the agent graphs (D-145)."""

import logging
from typing import Any, Dict, Optional

from gotham.interface.cli.scraper_base import ScraperMixinBase, logger


class AgentWiringMixin(ScraperMixinBase):
    """Mixin of ``SECDataScraperApp``: building and running the agent graphs."""

    def _ensure_audit(self) -> None:
        """Install the terminal presenter, JSONL audit trail and run session.

        All three are observability and installed exactly once per process: the
        presenter narrates every agent step to the terminal, the audit writes
        the same events to ``.filings_agent/audit.jsonl`` and the session is the
        durable resume ledger.  A failure in any of them is logged at debug
        level and never affects processing.
        """
        if getattr(self, "_audit_checked", False):
            return
        self._audit_checked = True
        try:
            from gotham.interface.cli.filings_presenter import install_presenter

            # Quiet by default: the live stage goes in the filing bar and only
            # the per-filing outcome (plus anomalies) is printed.  Rich's
            # markup=False keeps our literal [tag] prefixes intact.
            verbose = bool(getattr(self.progress, "verbose", False))
            _trace_log = logging.getLogger("pipeline.trace")
            self._presenter = install_presenter(
                writer=(
                    (lambda msg: self.progress.console.print(msg, markup=False))
                    if verbose
                    else (lambda msg: _trace_log.info("%s", msg))
                ),
                stage_writer=self.progress.set_filing_status,
                # -v (or AGENT_STEPS=1) restores the full per-node trace.
                detailed=True if verbose else None,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"presenter install failed: {e}")
        try:
            from gotham.infrastructure.observability.audit_log import install_audit

            self._audit = install_audit()
            if self._audit is not None:
                logger.info(f"agent audit trail: {self._audit.path}")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"audit install failed: {e}")
        try:
            from gotham.infrastructure.observability.session_ledger import build_session

            self._agent_session = build_session()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"agent session unavailable: {e}")

    def _agent_event_sink(self):
        """Structured agent-event sink for the audit trail (or None)."""
        return getattr(self._audit, "agent_event", None)

    def _build_reconciliation_service(self):
        """Lazily build the SEC companyfacts reconciliation service."""
        if self._reconciliation_service is None:
            from gotham.infrastructure.storage.mongo.client import create_mongo_client
            from gotham.application.normalization.companyfacts import (
                CompanyFactsReconciliationService as _ReconService,
            )

            recon_db = create_mongo_client(self._reconciliation_db_uri)[
                self._reconciliation_db_name
            ]
            self._reconciliation_service = _ReconService(recon_db, self.sec_client)
        return self._reconciliation_service

    def _build_company_agent_graph(self):
        """Build the company-stage graph (P7) over the normalizer's target DB."""
        from gotham.application.filings.company_pipeline import build_company_graph
        from gotham.infrastructure.storage.mongo.validation_reports import (
            ValidationReportStore,
        )

        report_store = ValidationReportStore(self._norm_service.db_connection.target_db)
        return build_company_graph(
            quarterly_service=self._quarterly_service,
            reconciliation_provider=self._build_reconciliation_service,
            report_store=report_store,
            enable_reconciliation=self.enable_reconciliation,
        )

    def _run_company_agent_stage(
        self, cik: str, ticker: str = ""
    ) -> Optional[Dict[str, Any]]:
        """Run the agent-owned company stage: quarterly deaccumulation →
        companyfacts reconciliation → validation-report finalization.

        Replaces the former inline post-processing. Every step is best-effort
        inside the graph, so a failure is recorded rather than raised.
        """
        statements = self._quarterly_accumulator.pop(cik, [])
        if not statements and not self.enable_reconciliation:
            return None
        self._ensure_audit()
        try:
            if self._company_graph is None:
                self._company_graph = self._build_company_agent_graph()
            from gotham.application.filings.state import (
                company_state_summary,
                new_company_state,
            )

            session = getattr(self, "_agent_session", None)
            state = new_company_state(
                cik=cik,
                ticker=ticker or cik,
                run_id=getattr(session, "run_id", None),
                quarterly_statements=statements,
                enable_reconciliation=self.enable_reconciliation,
            )
            final = self._company_graph.invoke(state)
            summary = company_state_summary(final)
            logger.info(f"company stage {cik}: {summary}")
            return summary
        except Exception as e:  # noqa: BLE001 — never fail the company run
            logger.warning(f"company agent stage failed for {cik}: {e}", exc_info=True)
            return None

    def _build_filing_agent_graph(self):
        """Build (and cache) the per-filing agent graph.

        The scraper owns the normalization service, so the graph receives the
        same service instance and the validation report store points at the
        same target database. This keeps the graph's persist node as the sole
        financial-data writer.
        """
        if self._filing_graph is not None:
            return self._filing_graph
        from gotham.application.filings.pipeline import build_filing_graph
        from gotham.infrastructure.storage.mongo.validation_reports import (
            ValidationReportStore,
        )

        report_store = ValidationReportStore(self._norm_service.db_connection.target_db)
        self._filing_graph = build_filing_graph(
            self._norm_service,
            report_store=report_store,
            on_event=self._agent_event_sink(),
        )
        return self._filing_graph

    def _build_guidance_only_agent_graph(self):
        """Build (and cache) the guidance-only agent graph (extract_guidance → save_guidance)."""
        if self._guidance_only_graph is not None:
            return self._guidance_only_graph
        from gotham.application.filings.pipeline import build_guidance_only_graph

        self._guidance_only_graph = build_guidance_only_graph(
            on_event=self._agent_event_sink(),
        )
        return self._guidance_only_graph
