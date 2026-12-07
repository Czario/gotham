# 02 — Refactor plan: gotham → layered `src/gotham` on Google ADK

> Stage 1 deliverable. On approval this file is saved as `docs/refactor/02-plan.md`
> (verbatim) and becomes the checklist ticked by every later step.

## Context

`gotham` was assembled from 2–3 projects by several AI agents (audit: `docs/refactor/01-audit.md`).
It has two drifting agent harnesses (filings: home-grown "ADK-like" runner + ReAct loop on
LangChain; earnings: LangGraph + a second ReAct loop), two LLM provider layers, a vendored
`normalization/` package that imports the app back (and is loaded twice), three DB packages,
and god files (4k+ lines). The test foundation (1,314 hermetic tests, goldens, loop contract
tests, evals) and local quality gates (`make check`, git hooks, ratchets) now exist on branch
`test-foundation`. Goal: a clean, layered architecture **without breaking any feature**.

**Owner decisions (2026-12-05):**
1. One package `src/gotham/`; `normalization/` is folded in (resolves ARCH-1/3, NAM-1/2).
2. **Google ADK (installed: google-adk 2.14.1) is the only agent framework**: loop, orchestration,
   sessions, memory, tools, model adapters (Gemini native, Claude via `anthropic_llm`,
   DeepSeek/Groq/Ollama/OpenAI via `LiteLlm`). LangGraph, LangChain model wrappers and the fake
   ADK runner are removed at the end of Stage 4.
3. ~~CD (Stage 6) = Make targets + scripts run locally~~. **Stage 6 (cloud readiness) is skipped** by owner
   decision (D-17, 2026-12-05). No hosted CI (no paid GitHub Actions).

## 1. Target architecture

### Layers (import direction: only downward; enforced by import-linter in `make check`)

```
interface        CLIs, workers, scripts, composition root (wires infrastructure into application)
   ↓
infrastructure   adapters: config, LLM providers (ADK BaseLlm), SEC/HTTP, XBRL/Arelle, Chromium gate,
   ↓             Mongo/Redis/file storage, observability
application      use cases: filings / earnings / normalization / guidance / company-profile pipelines,
   ↓             agents (prompts sections + tool sets + policies), ports (Protocols) for everything external
harness          the agent runtime on Google ADK: model registry, tools, context, loop policies,
   ↓             orchestration, tracing/usage. Generic — knows nothing about filings or earnings.
domain           pure Python: forms, periods/fiscal math, concepts, statement models, validation rules,
                 decision policy, earnings math (scale/currency/deaccumulation), typed errors. No I/O.
```

Hard rules (import-linter contracts + one AST test):
- `domain` imports nothing from gotham except `domain`; no `pymongo`, `redis`, `requests`, `google.*`, `litellm`.
- `harness` may import `domain` and `google.adk`/`google.genai` types; never `application`/`infrastructure`.
- `application` may import `harness`, `domain`; talks to the outside **only through ports** in
  `application/ports.py`; never `infrastructure`, never `pymongo`/`redis`/`requests`/provider SDKs.
- Only `infrastructure/llm/` imports provider SDKs (`litellm`, `google.genai` model calls, `anthropic`).
- Only `harness/context/` builds model-facing prompts: agents declare `PromptSection`s; an AST test
  fails if `LlmAgent(instruction=…)` or raw system strings are built anywhere else.
- `interface` is the only layer that reads CLI args/env directly and wires adapters (composition root).

### Ports and adapters

| Concern | Port (where) | Adapters (where) |
|---|---|---|
| **Model providers** | ADK `BaseLlm` + `harness/models/registry.py`: role → `ModelSpec(provider, model_id, capabilities{tool_calling, json_schema, context_window, prompt_caching, max_output_tokens, cost_per_mtok})` | `infrastructure/llm/`: `gemini.py` (ADK `Gemini`), `claude.py` (ADK `anthropic_llm`), `litellm_models.py` (DeepSeek, Groq, Ollama, OpenAI), `cache.py` (dev cache, keyed incl. tools+model), `rate_limit.py` (Groq TPM) |
| **Tools** | `harness/tools/`: `registry.py` (unique names, ADK `FunctionTool` from typed pydantic args), `schema.py` (validation → "Tool error: …"), `permissions.py` (`read` / `write` / `destructive`; enforced in `before_tool_callback`; destructive needs explicit run grant), `caps.py` (per-tool result caps + pagination hint), `sandbox.py` (safe AST calculator, literal/timeout-bounded search, path jail) | tool *sets* live with their agents in `application/*/tools/`; document tools shared in `harness/tools/documents.py` |
| **Context** | `harness/context/`: `sections.py` (static → dynamic ordering, cache-friendly), `assembly.py` (renders instruction + first user turn; the ONLY prompt builder), `budget.py` (per-model token counting via capability: provider `count_tokens` or calibrated estimator), `compaction.py` (deterministic: replace consumed tool results with stubs, oldest first), `untrusted.py` (delimit/label filer text), `memory.py` (MemoryPort; ADK MemoryService adapter) | storage of memory: `infrastructure/storage/mongo/agent_memory.py` |
| **Agent loop** | `harness/loop/`: `agent.py` builds ADK `LlmAgent`; `policies.py` = finalize tool + validator, nudge, non-resolving-turn exit, repeat detection, step cap (`RunConfig.max_llm_calls`), as ADK callbacks; `parse.py` (one `parse_llm_json`) | — |
| **Orchestration** | `harness/orchestration/`: `step.py` (`FunctionStep(BaseAgent)` over typed state), `pipeline.py` (`SequentialAgent` with early exit), `background.py` (`ParallelAgent` join with timeout + cancel), `deadline.py`, `recovery.py` (typed retry policy) | sessions: ADK `InMemorySessionService` (dev/tests), `DatabaseSessionService`/Mongo (later, if needed; Stage 6 skipped) |
| **Storage** | `application/ports.py`: `ConceptRepo`, `ValueRepo`, `CompanyRepo`, `GuidanceRepo`, `RunReportRepo`, `AgentMemoryRepo`, `JobQueue`, `ProgressSink`, `FileStore` (HTML cache, IR PDFs), `Lock` | `infrastructure/storage/{mongo,redis,files}/` |
| **External data** | `SecGateway` (submissions, filings, exhibits), `XbrlExtractor`, `ValueVerifier` (the SEC gate) | `infrastructure/sec/` (one `SecHttpClient`: UA, shared limiter, retry), `infrastructure/xbrl/`, `infrastructure/verification/` |
| **Config** | `infrastructure/config/settings.py`: one typed `Settings` (pydantic-settings), env-only, loaded once in `interface`; injected | `.env.example` generated from it |
| **Observability** | `harness/tracing/`: events, `UsageRecord` (run_id, agent, model, tokens in/out/cached, latency, cost), transcript recorder port; ADK OpenTelemetry | `infrastructure/observability/` (logging bootstrap, JSON logs, run log files, audit/usage sinks) |
| **Errors** | `domain/errors.py`: `GothamError` → `ConfigError`, `ProviderError`(`retryable`), `ContextOverflowError`(non-retryable), `ToolError`, `VerificationError`, `DataIntegrityError`, `CancelledError`… | classification by type, not substring |

### Target folder tree

```
src/gotham/
  domain/
    errors.py  numbers.py  forms.py  sec_urls.py
    periods/        fiscal.py  selectors.py  normalizer.py  fiscal_year_extractor.py  filing_period.py
    concepts/       canonical.py  aliases.py  row_identity.py  labels.py  hierarchy.py  hierarchy_identity.py  derived.py
    statements/     models.py
    filings/        decision.py  validation/{common,coverage,cross_statement,findings,math,periods,plausibility,report,restatements,sec_presentation_diff,structure,validator}.py
    earnings/       period.py  scale.py  currency.py  deaccumulate.py  derive.py
  harness/
    models/         registry.py  capabilities.py
    tools/          registry.py  schema.py  permissions.py  caps.py  sandbox.py  documents.py
    context/        sections.py  assembly.py  budget.py  compaction.py  untrusted.py  memory.py
    loop/           agent.py  policies.py  parse.py
    orchestration/  step.py  pipeline.py  background.py  deadline.py  recovery.py
    tracing/        events.py  usage.py  transcripts.py  hooks.py
  application/
    ports.py
    xbrl_ingest/    service.py  q4.py  deaccumulation.py
    filings/        state.py  pipeline.py  company_pipeline.py  batch.py
                    steps/{fetch_filing,xbrl_extract,normalize,validate,hierarchy,decide,persist,guidance,company}.py
                    agents/{hierarchy,decide,guidance,breakdowns,html_extract,fix_hierarchy,stock_audit}/{agent,prompts}.py
                    tools/{filing,hierarchy,html_table,review,xbrl}.py
    earnings/       state.py  pipeline.py  backfill.py  memory.py  q4.py
                    steps/{fetch,period,check,concepts,extract,save,save_guidance,q4}.py
                    agents/{period,extraction,indexer,semantic_mapping}.py  prompts.py  tools.py  industry.py
    normalization/  service.py  quarterly.py  comparative.py  companyfacts.py  duplicate_prevention.py
                    restatements/{backfill,evidence,revision_tracker}.py
    guidance/       extraction.py
    company_profile/agent.py
    reporting/      run_report.py
  infrastructure/
    config/         settings.py  (+ temporary filings.py earnings.py normalization.py until C1)
    llm/            gemini.py  claude.py  litellm_models.py  cache.py  rate_limit.py  (+ temporary filings_llm.py earnings_llm.py until C5)
    sec/            http.py  submissions.py  edgar.py  url_detector.py  ticker_resolver.py  rate_limiter.py
    xbrl/           parser.py  statement_processor.py  presentation.py  sec_data_extractors.py
                    dimensional_extractor.py  dimensional_filters.py  dimensional_context_filters.py  transformers.py  data_transformers.py
    verification/   sec_html_gate.py  browser_pool.py
    documents/      html.py  http_fetch.py  browser_fetch.py  mda.py
    storage/mongo/  client.py  config.py  normalization_repos.py  earnings_values.py  guidance_store.py
                    filings_guidance.py  earnings_guidance.py  agent_memory.py  run_reports.py  validation_reports.py  sessions.py
    storage/redis/  client.py  queue.py  progress.py  locks.py
    storage/files/  local_store.py
    observability/  logging.py  run_logger.py  run_log_file.py  audit_log.py  session_ledger.py  error_handling.py
  interface/
    composition.py
    cli/            sec_scraper.py  filings_agent.py  earnings.py  earnings_backfill.py  earnings_failures.py
                    earnings_ui.py  progress_ui.py  filings_presenter.py
    workers/        xbrl_worker.py  earnings_worker.py  run_all.py  health.py
    scripts/        backfill_guidance_period_type.py  normalization/{backfill_dimension_parents,backfill_parent_linkage,prune_disclosure_dimensions,repair_orphan_values}.py
tests/   (stays at repo root; mirrors layers in the final step; tests/support is the test kit)
tools/quality/  (gates)   scripts/*.sh (ops shell)   docs/   docker/   data/reference/
```

## 2. Old path → new path (every source file)

Abbreviations: `D`=`src/gotham/domain`, `H`=`…/harness`, `A`=`…/application`, `I`=`…/infrastructure`,
`X`=`…/interface`, `NS`=`normalization/src/data_normalization_service`. **del** = deleted (reason).
"→ C*n*" = further merged/split in that Stage-4 step. Moves in Stage 3 keep the old path importable
through an **identity alias** (`sys.modules[old] = new module`) until step S3.17, so monkeypatching
and the public-API goldens keep working.

**Root**
| Old | New |
|---|---|
| `__init__.py` | del (repo root must not be a package, ENV-9) — **done S3.1** |
| `sec_scraper_cli.py` | split: `A/xbrl_ingest/service.py` (`SECDataScraperApp`), `A/xbrl_ingest/{q4,deaccumulation}.py` (→C14), `D/sec_urls.py` (`parse_sec_filing_url`), `X/cli/sec_scraper.py` (`main`, `load_statement_cli`); dead fns del (DEAD-12) |
| `main_filing_agent.py` | `X/cli/filings_agent.py` |
| `worker_10kq.py` | del (script → `X/workers/xbrl_worker:main`) |
| `worker_progress.py` | `I/storage/redis/progress.py` (→C13 merge with EA progress) |
| `redis_queue.py`, `redis_worker.py` | del (DEAD-4) |
| `run_tests.py` | del (DEAD-12; Makefile) |
| `stocks_download.txt` | `data/reference/stocks_download.txt` (owner to confirm or del) |
| `env.example` | `.env.example`, generated from `Settings` (C1) |
| `pyproject.toml`, `uv.lock`, `pytest.ini`, `pyrightconfig.json`, `ruff.toml`, `ruff-baseline.toml`, `Makefile`, `.pre-commit-config.yaml` | kept; packaging → src layout (S3.1); deps trimmed (C8, Stage 7) |
| `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `docker/chrome-seccomp.json` | kept; only entry points updated (S3.15); no rewrite (Stage 6 skipped) |
| `README.md`, `docs/*.md`, `data/reference/sec_company_tickers.json` | kept (README updated; ticker file path via `Settings`) |

**api/, cli/, data_access/, database/, db/, workers/, scripts/**
| Old | New |
|---|---|
| `api/__init__.py` | del |
| `api/sec_client.py` | `I/sec/submissions.py` (DB read → `CompanyRepo`, C4) |
| `cli/__init__.py`, `cli/commands/__init__.py` | del |
| `cli/forms.py` | `D/forms.py` (NAM-4) |
| `cli/main.py` | del (DEAD-5) |
| `cli/progress.py` | `X/cli/progress_ui.py` |
| `data_access/mongodb_repositories.py` | del (DEAD-4) |
| `database/__init__.py`, `database/config/__init__.py`, `database/repositories/__init__.py`, `database/config/schema_base.py` | del |
| `database/config/mongodb_config.py` | `I/storage/mongo/config.py` (→C1 Settings) |
| `database/config/mongodb_dimensional_config.py` | `I/storage/mongo/dimensional_config.py` (test-only; del in S3.16 if still unused) |
| `database/repositories/repositories.py` | del (DEAD-4) |
| `db/__init__.py`, `db/mongo/__init__.py` | del |
| `db/mongo/repositories.py` | del (DEAD-1) |
| `db/redis/queue.py` | `I/storage/redis/queue.py` |
| `workers/__init__.py` | del |
| `workers/queue_worker.py` | `X/workers/xbrl_worker.py` |
| `workers/run_all.py` | `X/workers/run_all.py` |
| `scripts/backfill_guidance_period_type.py` | `X/scripts/backfill_guidance_period_type.py` |
| `scripts/phase6_6k_staging_pilot.sh` | `scripts/phase6_6k_staging_pilot.sh` (kept) |

**core/**
| Old | New |
|---|---|
| `core/__init__.py`, `core/extractors/__init__.py`, `core/processors/__init__.py`, `core/transformers/__init__.py`, `core/filing_processor.py` (0 B) | del |
| `core/extractors/xbrl_parser.py` | `I/xbrl/parser.py` (export/demo L3183-4250 del, DEAD-2) |
| `core/extractors/sec_presentation_extractor.py` | `I/xbrl/presentation.py` |
| `core/extractors/sec_data_extractors.py` | `I/xbrl/sec_data_extractors.py` |
| `core/extractors/dimensional_data_extractor.py` | `I/xbrl/dimensional_extractor.py` |
| `core/extractors/dimensional_filters.py` | `I/xbrl/dimensional_filters.py` |
| `core/extractors/dimensional_context_filters.py` | `I/xbrl/dimensional_context_filters.py` |
| `core/extractors/dimensional_standardizer.py`, `core/extractors/fact_identifier.py` | del (DEAD-4) |
| `core/processors/statement_processor.py` | `I/xbrl/statement_processor.py` (URL chain del, DEAD-3) |
| `core/processors/derived_concepts.py` | `D/concepts/derived.py` (if I/O found: `A/xbrl_ingest/derived.py`) |
| `core/processors/q4_calculator.py` | `A/xbrl_ingest/q4.py` (writes via `ValueRepo`, ARCH-6; →C14) |
| `core/transformers/advanced_transformers.py` | `I/xbrl/transformers.py` (period fns → `D/periods`, C11) |
| `core/transformers/data_transformers.py` | `I/xbrl/data_transformers.py` |

**utilities/**
| Old | New |
|---|---|
| `utilities/__init__.py`, `utilities/helpers/__init__.py` (re-exports; importers updated), `utilities/filters/{__init__,dimensional_filters}.py`, `utilities/validation/{__init__,error_handling}.py`, `utilities/logging/{__init__,logger_config}.py` | del (shims) |
| `utilities/helpers/period_utils.py` | `D/periods/fiscal.py` |
| `utilities/helpers/period_selectors.py` | `D/periods/selectors.py` (dupes → C11) |
| `utilities/helpers/period_normalizer.py` | `D/periods/normalizer.py` |
| `utilities/helpers/fiscal_year_extractor.py` | `D/periods/fiscal_year_extractor.py` |
| `utilities/helpers/error_handling.py` | `I/observability/error_handling.py` (→C10) |
| `utilities/helpers/logger_config.py` | `I/observability/logging.py` (→C2) |
| `utilities/helpers/ticker_resolver.py` | `I/sec/ticker_resolver.py` (→C11) |
| `utilities/sec_rate_limiter.py` | `I/sec/rate_limiter.py` (→C3) |
| `utilities/sec_url_detector.py` | `I/sec/url_detector.py` (→C3) |
| `utilities/sec_filing_classifier.py` | del with its test (test-only, DEAD-4) |
| `utilities/logging/filing_failure_logger.py` | del (DEAD-4) |

**shared/**
| Old | New |
|---|---|
| `shared/__init__.py` | del |
| `shared/sec_html_sign.py` | `I/verification/sec_html_gate.py` (+ `browser_pool.py` split in C6) |
| `shared/guidance.py` | `A/guidance/extraction.py` (`_coerce_number` → `D/numbers.py`) |
| `shared/guidance_store.py` | `I/storage/mongo/guidance_store.py` |
| `shared/hooks.py` | `H/tracing/hooks.py` |
| `shared/run_logger.py` | `I/observability/run_logger.py` |
| `shared/run_report.py` | `A/reporting/run_report.py` (builders/diff) + `I/storage/mongo/run_reports.py` (save/snapshot) |
| `shared/company_profile.py` | `A/company_profile/agent.py` (doc tools → `H/tools/documents.py` C6; HTTP → `I/sec`) |

**filings_agent/**
| Old | New |
|---|---|
| `__init__.py`, `agent/__init__.py`, `hierarchy/__init__.py`, `integrations/__init__.py`, `review/__init__.py`, `hooks.py` (shim) | del |
| `adk/__init__.py`, `adk/harness.py`, `adk/builtin_tools.py` | `H/orchestration/legacy_runner.py` in S3.12, **del in C8** (replaced by real ADK) |
| `agent/loop.py` | `H/loop/filings_loop.py` (S3.10) → `H/loop/{agent,policies}.py` (C7) |
| `agent/prompts.py` | `A/filings/agents/guidance/prompts.py` (dead prompts del, DEAD-10) |
| `agent/hierarchy_prompts.py` | `A/filings/agents/hierarchy/prompts.py` |
| `agent/guidance.py` | `A/filings/agents/guidance/agent.py` |
| `agent/number_utils.py` | del (DEAD-10; live helpers → `D/numbers.py`) |
| `audit.py` | `I/observability/audit_log.py` |
| `batch.py` | `A/filings/batch.py` |
| `company_graph.py` | `A/filings/company_pipeline.py` |
| `config.py` | `I/config/filings.py` (→C1) |
| `decision.py` | `D/filings/decision.py` |
| `graph.py` | `A/filings/pipeline.py` |
| `hierarchy/identity.py` | `D/concepts/hierarchy_identity.py` |
| `integrations/guidance.py` | `I/storage/mongo/filings_guidance.py` |
| `llm.py` | `I/llm/filings_llm.py` (S3.9) → `I/llm/*` (C5) |
| `mda.py` | `I/documents/mda.py` |
| `period.py` | `D/periods/filing_period.py` |
| `presenter.py` | `X/cli/filings_presenter.py` |
| `recovery.py` | `H/orchestration/recovery.py` (inactive LLM judge del, DEAD-10) |
| `reports.py` | `I/storage/mongo/validation_reports.py` |
| `session.py` | `I/observability/session_ledger.py` (→ ADK SessionService adapter, C8) |
| `state.py` | `A/filings/state.py` |
| `nodes/__init__.py` | `A/filings/steps/__init__.py` |
| `nodes/{fetch_filing,xbrl_extract,normalize,validate,persist,guidance,company}.py` | `A/filings/steps/{same}.py` |
| `nodes/decide.py` | `A/filings/steps/decide.py` + `A/filings/agents/decide/` |
| `nodes/hierarchy_agent.py` | `A/filings/steps/hierarchy.py` + `A/filings/agents/hierarchy/agent.py` |
| `nodes/fix_hierarchy.py` | `A/filings/agents/fix_hierarchy/agent.py` |
| `nodes/revenue_cost_breakdowns.py` | `A/filings/agents/breakdowns/agent.py` |
| `nodes/html_extract_agent.py` | `A/filings/agents/html_extract/agent.py` |
| `nodes/stock_audit.py` | `A/filings/agents/stock_audit/agent.py` (dead LLM path del) |
| `tools/__init__.py` | `A/filings/tools/__init__.py` |
| `tools/{filing_tools,hierarchy_tools,html_table_tools,review_tools,xbrl_tools}.py` | `A/filings/tools/{filing,hierarchy,html_table,review,xbrl}.py` (calc → `H/tools/sandbox.py`, C6) |
| `tools/guidance_tools.py` | `H/tools/documents.py` (merge with EA/company_profile doc tools, C6) |
| `validation/{__init__,common,coverage,cross_statement,findings,math,periods,plausibility,report,restatements,sec_presentation_diff,structure,validator}.py` | `D/filings/validation/{same}.py` (any module with I/O → `A/filings/validation/`) |

**earnings_agents/**
| Old | New |
|---|---|
| `__init__.py`, `cli/__init__.py`, `integrations/__init__.py`, `hooks.py` (shim), `agent/guidance.py` (6-line shim) | del |
| `agent/loop.py` | `H/loop/earnings_loop.py` (S3.10) → `H/loop/*` (C7) |
| `agent/pipeline.py` | `A/earnings/agents/extraction.py` (1,123-line fn split in C9/Stage 7 along prompt/loop/gates seams) |
| `agent/period.py` | `A/earnings/agents/period.py`; `DetectedPeriod` & parsing → `D/earnings/period.py` (breaks the EA cycle) |
| `agent/prompts.py` | `A/earnings/prompts.py` (rendered via `H/context` in C7) |
| `agent/tools.py` | `A/earnings/tools.py` (doc tools → `H/tools/documents.py`, calc → `H/tools/sandbox.py`, C6) |
| `agent/indexer.py` | `A/earnings/agents/indexer.py` |
| `agent/derive.py` | `D/earnings/derive.py` (pure) + `A/earnings/agents/semantic_mapping.py` (LLM call) |
| `agent/memory.py` | `A/earnings/memory.py` + `I/storage/mongo/agent_memory.py` |
| `agent/currency.py`, `agent/scale.py`, `agent/deaccumulate.py` | `D/earnings/{currency,scale,deaccumulate}.py` (tool wrappers → `A/earnings/tools.py`) |
| `agent/industry.py` | `A/earnings/industry.py` (a prompt section) |
| `backfill.py` | `A/earnings/backfill.py` |
| `config.py` | `I/config/earnings.py` (→C1) |
| `filelog.py` | `I/observability/run_log_file.py` |
| `graph.py` | `A/earnings/pipeline.py` (LangGraph until C8) |
| `llm.py` | `I/llm/earnings_llm.py` (S3.9) → `I/llm/*` (C5) |
| `progress.py` | `I/storage/redis/progress.py` (C13 merge) |
| `registry.py` | `I/sec/ticker_resolver.py` (merged, C11) |
| `state.py` | `A/earnings/state.py` |
| `integrations/edgar.py` | `I/sec/edgar.py` |
| `integrations/http.py`, `integrations/html.py`, `integrations/playwright.py` | `I/documents/{http_fetch,html,browser_fetch}.py` |
| `integrations/normalize.py` | `I/storage/mongo/earnings_values.py` |
| `integrations/guidance.py` | `I/storage/mongo/earnings_guidance.py` |
| `integrations/mongo.py` | `I/storage/mongo/earnings_docs.py` (dead parts del in S3.16, DEAD-11) |
| `integrations/q4.py` | `A/earnings/q4.py` (+ repo calls via ports) |
| `integrations/redis.py` | `I/storage/redis/client.py` |
| `nodes/{fetch,check,concepts,save,save_guidance,q4}.py` | `A/earnings/steps/{same}.py` |
| `nodes/detect.py` | del (legacy, DEAD-11) |
| `cli/earnings.py` | `X/cli/earnings.py` |
| `cli/backfill.py` | `X/cli/earnings_backfill.py` |
| `cli/failures.py` | `X/cli/earnings_failures.py` |
| `cli/run_ui.py` | `X/cli/earnings_ui.py` |
| `cli/worker.py` | `X/workers/earnings_worker.py` |

**normalization/** (folded in; `data-normalization-service` package removed)
| Old | New |
|---|---|
| `normalization/pyproject.toml`, `normalization/main.py`, `NS/__init__.py`, `NS/cli.py` | del (DEAD-6) |
| `NS/core/__init__.py`, `NS/database/__init__.py`, `NS/services/__init__.py`, `NS/utils/__init__.py` | del |
| `NS/core/models.py` | `D/statements/models.py` |
| `NS/core/row_identity.py` | `D/concepts/row_identity.py` |
| `NS/core/concept_canonicalization.py` | `D/concepts/canonical.py` (aliases → `D/concepts/aliases.py`, C11) |
| `NS/core/config.py` | `I/config/normalization.py` (→C1) |
| `NS/core/logging_config.py` | `I/observability/logging.py` (C2 merge) |
| `NS/database/database.py` | `I/storage/mongo/normalization_repos.py` (dead finders del, DEAD-8) |
| `NS/database/tracker.py` | del (DEAD-6/8; verify no live importer in S3.16) |
| `NS/services/normalization_service.py` | `A/normalization/service.py` (split in C9/Stage 7; dead chain del, DEAD-8) |
| `NS/services/quarterly_service.py` | `A/normalization/quarterly.py` (dead body del, NS-1) |
| `NS/services/comparative_extractor.py` | `A/normalization/comparative.py` |
| `NS/services/companyfacts_reconciliation.py` | `A/normalization/companyfacts.py` (or del, DEAD-9 — owner decision D4) |
| `NS/services/restatement_backfill_service.py` | `A/normalization/restatements/backfill.py` (takes a port, not `SECDataScraperApp`) |
| `NS/services/restatement_evidence_engine.py` | `A/normalization/restatements/evidence.py` |
| `NS/services/revision_tracker.py` | `A/normalization/restatements/revision_tracker.py` |
| `NS/utils/duplicate_prevention.py` | `A/normalization/duplicate_prevention.py` |
| `NS/utils/hierarchy.py` | `D/concepts/hierarchy.py` (dead fns del) |
| `NS/utils/label_cleaning.py` | `D/concepts/labels.py` |
| `NS/utils/progress.py` | `I/observability/normalization_progress.py` |
| `NS/utils/taxonomy.py`, `normalization/us-gaap-taxonomy/**` (42 MB), `concept_labels_cache.json` | del (DEAD-7) |
| `normalization/scripts/*.py`, `normalization/scripts/README.md` | `X/scripts/normalization/` |
| `normalization/README.md`, `normalization/docs/*.md` | `docs/normalization/` |

**Tests:** `tests/` stays at the root; `normalization/tests/**` → `tests/unit/normalization/` (byte-identical/drifted duplicates dropped, DUP-19). Test *imports* switch to new paths in S3.17; folders are re-grouped by layer (`tests/unit/{domain,harness,application,infrastructure,interface}`) in the same step. `tests/support`, `tests/golden`, `tests/cassettes`, `tests/evals` unchanged.

## 3. Duplicate groups → single implementation

| Group | Single implementation | Step |
|---|---|---|
| DUP-1/HAR-5/DEP-2 LLM layers (FA/EA llm.py, google-genai direct, fake ADK, litellm) | ADK `BaseLlm` adapters in `I/llm/` + `H/models/registry.py` | C5 |
| DUP-2 two agent loops | `H/loop/` on ADK `LlmAgent` + policy callbacks (FA vs EA differences become `LoopPolicy` config) | C7 |
| Orchestration (LangGraph, fake ADK runner, guidance thread) | `H/orchestration/` on ADK `SequentialAgent`/`ParallelAgent` | C8 |
| DUP-3 config modules + 9 bool idioms | `I/config/settings.py` + `env_bool` | C1 |
| DUP-4 JSON output parsing ×7 | `H/loop/parse.py::parse_llm_json` (caller quirks kept as options until Stage 5) | C9 |
| DUP-5 document tools ×3 | `H/tools/documents.py` | C6 |
| DUP-6/7/8 SEC UA, rate limiters, retry | `I/sec/http.py::SecHttpClient` (per-caller UA kept in C3; unified in Stage 5) | C3 |
| DUP-9/10 MongoClient sites, DB-name resolution | `I/storage/mongo/client.py` factory + `Settings.database_name` | C4 |
| DUP-11 Redis clients, progress publishers, worker helpers | `I/storage/redis/{client,progress}.py` + `X/workers/base.py` | C13 |
| DUP-12 deaccumulation ×5, Q4 ×3 | `D/earnings/deaccumulate.py` (math) + `A/xbrl_ingest/{deaccumulation,q4}.py` | C14 |
| DUP-13 form/statement constants | `D/forms.py` | C11 |
| DUP-14 period/fiscal logic | `D/periods/` | C11 |
| DUP-15 ticker/CIK resolution ×5 | `I/sec/ticker_resolver.py` | C11 |
| DUP-16 logging setup ×4 | `I/observability/logging.py::configure()` called only in `X` | C2 |
| DUP-17 concept alias lists | `D/concepts/aliases.py` | C11 |
| DUP-18 Arelle filter, polluted-path regex, CIK normalize, label cleaning | `I/xbrl/parser.py`, `D/concepts/{row_identity,labels}.py`, `D/forms.normalize_cik` | C11 |
| DUP-19 duplicate tests | one copy under `tests/unit/normalization/` | S3.17 |
| DUP-20 sibling repo `../earning_agent` | archive (owner action, outside this repo) | Stage 7 note |
| Error handling (substring classification ×2, safe_processing_operation) | `D/errors.py` + `H/orchestration/recovery.py` (type-based) | C10 |
| Tool execution (2 dispatch loops, 2 cap tables, 2 calculators) | `H/tools/` registry/caps/sandbox | C6 |
| "Auth" (no user auth exists; credentials = provider keys, SEC UA) | `Settings` secrets fields (`SecretStr`) + `I/llm` | C1 |

## 4. Fix for every harness-design issue (audit §B) — all in Stage 5, one commit each, "behavior change"

| ID | Fix | Module |
|---|---|---|
| HAR-1 | Per-model token count before each call; hard budget; deterministic compaction (consumed tool results → stubs, oldest first); `ContextOverflowError` when still over | `H/context/{budget,compaction}.py` |
| HAR-2 | Ollama `num_ctx` from capability ≥ assembled prompt + reserve; refuse to start below minimum | `I/llm/litellm_models.py`, `H/models` |
| HAR-3 | Overflow → typed non-retryable; FA no longer swallows it; worker dead-letters immediately | `D/errors.py`, `H/orchestration/recovery.py`, `X/workers` |
| HAR-4 | Missing finalize = non-resolving turn; validator also runs on recovered JSON; EA recovery handles `__evidence__` | `H/loop/policies.py` |
| HAR-5 | Done by C5 (structural); Stage 5 adds capability checks at startup | `H/models/registry.py` |
| HAR-6 | Per-job token/$ budget + wall-clock deadline in `RunContext`, enforced in before-model callback; heartbeat stops at deadline | `H/orchestration/deadline.py`, `H/tracing/usage.py` |
| HAR-7 | Classify by exception type; regex on numbers removed | `H/orchestration/recovery.py` |
| HAR-8 | `persist` not retried; idempotent writes (upsert keys) | `A/filings/steps/persist.py` |
| HAR-9 | Background guidance: join with timeout, cancel on every terminal route, stop event | `H/orchestration/background.py` |
| HAR-10 | Agent failures emitted as events/metrics; EA identity gate fails **closed** | `H/tracing`, `A/earnings/agents/extraction.py` |
| HAR-11 | Index per exhibit; concept list paged through a tool; large blobs in `FileStore`, not state | `A/earnings`, `I/storage/files` |
| HAR-12 | Prompts as composable sections with one owner per rule; contradictions removed (eval-checked) | `H/context/sections.py`, `A/*/prompts` |
| HAR-13 | Static sections first, per-filing data last in the user turn; provider cache markers where supported | `H/context/assembly.py` |
| HAR-14 | Dev cache key includes tools + model | `I/llm/cache.py` |
| HAR-15 | Typed pydantic tool args (no JSON-in-string); JSON-schema mode where capable; `max_output_tokens` set | `H/tools/schema.py`, agents' tools |
| HAR-16 | Provider capability validated at startup; unsupported tool calling fails loudly | `H/models/registry.py` |
| HAR-17 | DeepSeek thinking + tools: test; disable thinking in tool loops if `reasoning_content` is dropped | `I/llm/litellm_models.py` |
| FA-1 | `fix_hierarchy`: dry-run diff by default, `--apply`, validator (every concept placed), transaction/backup | `A/filings/agents/fix_hierarchy` |
| FA-2 | Hierarchy repair deletes moved into persist behind the decision gate; no `except: pass` | `A/filings/steps/{hierarchy,persist}.py` |
| EA-6 | Memory committed only after successful save; provenance+expiry; `$push/$slice` newest; not in period prompt | `A/earnings/memory.py`, `I/storage/mongo/agent_memory.py` |
| EA-2 then EA-1 | Replace scoped to earnings rows, write-first then sweep with save token, transaction; then wire `replace/reload` → `force_replace` (KB-4/KB-5) | `I/storage/mongo/earnings_values.py`, `A/earnings/state.py` |
| EA-3 / EA-4 | Groq limiter admits oversize request (FA fix); cache wrapper supports tools (moot after C5; regression tests kept) | `I/llm/rate_limit.py`, `I/llm/cache.py` |
| FA-3 | ADK sessions deleted after run; no raw HTML in session state | `H/orchestration/pipeline.py` |
| CONC-1 | Per-CIK Redis lock (lease) around write phases; optimistic version on hierarchy | `I/storage/redis/locks.py`, ports `Lock` |
| CONC-2 | `contextvars.copy_context()` for threads; per-loop diagnostics handler | `H/tracing/hooks.py` |
| CONC-3 | Ledgers → Mongo (or per-process files); resume key includes code/prompt version | `I/observability/session_ledger.py` |
| CONC-4 | Locked lazy singletons (moot after C4); re-queue backoff grows with attempts | `I/storage/{mongo,redis}` |
| OBS-1 | `UsageRecord` per model call (tokens, cached, latency, cost, model, run_id) → Mongo | `H/tracing/usage.py` |
| OBS-2 | Replayable transcripts per run (messages, tool I/O, model, usage, prompt hash); feeds cassettes/evals | `H/tracing/transcripts.py` |
| OBS-3 | Run record for every terminal state; `earnings-failures` reads it | `A/reporting`, `X/cli/earnings_failures.py` |
| OBS-4 | Rotation; curl verbose → DEBUG; normalization loggers propagate | `I/observability` |
| OBS-5 | ADK OpenTelemetry tracing enabled via setting (exporter: none configured; Stage 6 skipped) | `H/tracing` |
| SEC-1 | Untrusted content delimited + labelled; findings out of system prompt; deterministic quote/evidence checks | `H/context/untrusted.py`, agents |
| SEC-2 | URL allowlist (https, sec.gov + configured IR hosts), private-IP block after DNS, size/page/time caps | `I/documents/http_fetch.py` |
| SEC-3 | `temporary_filing_id` must be a UUID; resolved path jailed to temp dir (KB-8) | `H/tools/sandbox.py` path jail, `X/workers/earnings_worker.py` |
| SEC-4 | Literal search or bounded regex | `H/tools/documents.py` |
| SEC-5 | `SecretStr` settings; provider error bodies redacted in logs/pubsub; written egress policy | `I/config`, `docs/` |
| SEC-6 | Explicit `--apply`/approval for destructive ops (replace, fix-hierarchy, promotions, memory) via `destructive` tool permission | `H/tools/permissions.py`, `X/cli` |
| SH-1 | **Done (D-133).** Owner policy decision first (D3); then unique-cell + period mapping + consumed-cell tracking, or retire the path | `I/verification/sec_html_gate.py` |
| SH-2 | `REQUIRE_CHROMIUM_SANDBOX` fail-closed | `I/verification/browser_pool.py` |
| SH-3 | Startup health check fails fast; withheld-ratio metric | `X/workers/health.py`, `H/tracing` |
| FA-5 | Each phantom flag wired or deleted (KB-20) | `I/config/settings.py` |
| EVAL-1 | Grow golden set (≈30 earnings docs, ≈20 XBRL hierarchies) from recorded transcripts; nightly `make eval-live` | `tests/evals` |
| EVAL-2 | Tests of deleted dead code removed with it | Stage 3/4 |

## 5. Migration plan

**Prerequisite S0:** commit the test foundation + quality gates on `test-foundation`, merge to `main`
(owner), then branch `refactor/architecture`. Every step below = one commit (Stage 4/5: one per concern/issue).

**Per-step "done":** tests green before starting; `make check` green after (real output pasted into
`progress.md`); coverage ≥ floor (floor raised if higher); no baseline grew; import-linter green;
mapping rows for the step ticked; `progress.md` + `decisions.md` updated; commit message
`refactor(sX.Y): …` (Stage 5: `fix(harness)!: … [behavior change]`). Two failed attempts → revert, stop, report.

**Protecting tests (abbrev.):** API = `tests/characterization/test_public_api_surface` (signatures, re-keyed by mapping);
CLI = CLI `--help` goldens; FP = forms/periods goldens; KB = known-bug characterization;
LOOP = `tests/harness/test_agent_loop_contract` (45); TOOLS = `tests/harness/test_tools` (schema goldens);
CTX = `tests/harness/test_context` (prompt goldens); INT = `tests/integration` (Mongo/Redis containers);
E2E = `tests/e2e`; EVAL = `make eval`; UNIT = existing unit suites.

### Stage 2 — encode the rules (one commit)
- [x] S2.1 AGENTS.md: layers, import directions, naming (snake_case modules, `*Repo`/`*Port`/`*Step`/`*Agent`), "where new code goes"; per-layer `src/gotham/*/AGENTS.md`; CLAUDE.md/GEMINI.md remain pointers.
- [x] S2.2 `import-linter` dev dep + `.importlinter` (layers + forbidden-SDK contracts) + AST prompt-builder test; `make lint-imports` added to `make check` and the pre-push hook. Contracts cover `gotham.*` only until S3.17, then add "gotham never imports legacy packages".
Tests: all; risk: none (tooling only).

### Stage 3 — moves (behavior identical; identity aliases at old paths)
Order is bottom-up so moved code only depends on already-moved code. **STOP** after every 3 steps and after S3.9, S3.10.

| Step | What | Protecting tests | Risk | Parallel |
|---|---|---|---|---|
| [x] S3.1 | `src/gotham` skeleton, src-layout packaging (console script names unchanged), alias helper `gotham._compat.alias()` + its tests (written first) | CLI, API, all | packaging/import path breakage in Docker | — |
| [x] S3.2 | `D/forms.py`, `D/errors.py` (hierarchy + `is_retryable`), `D/periods/*`, `D/periods/filing_period.py`. Deferred (they extract single functions from larger modules, which a whole-module alias cannot do): `D/sec_urls.py` → C11 (`sec_scraper_cli.parse_sec_filing_url` duplicates `D/forms.parse_sec_filing_url`), `D/numbers.py` → C9/C11 | FP, API, UNIT | 17 importers of period_utils | — |
| [x] S3.3 | `D/statements/{models,statement_type}`, `D/concepts/{row_identity,canonical,hierarchy,labels,hierarchy_identity,derived}`, `D/filings/{decision,validation/*}`, `D/earnings/{currency,scale,period}` (`DetectedPeriod` + parsers out of `agent/period.py`, re-exported). Found to do I/O, so NOT domain (decisions D-25): `agent/deaccumulate.py` (Mongo) and `agent/derive.py` (LLM + Mongo) → move whole in S3.13, pure parts split out in C14/C9 | API, KB, UNIT, INT | hidden I/O in "pure" modules → place in `A` instead | — |
| **STOP 1** | | | | |
| [x] S3.4 | `I/config/{filings,earnings,normalization}.py` moved as-is (import-time env reads preserved; same `.env` found, pinned by `test_config_env_lookup`) | API, CLI, integration creds tests | import-order of `load_dotenv` | — |
| [x] S3.5 | `I/storage/mongo/{normalization_repos,earnings_values,earnings_guidance,earnings_docs,guidance_store,validation_reports,filings_guidance,dimensional_config}`, `I/storage/redis/{queue,client,progress}`, `database/config/mongodb_config.py` → `I/config/mongodb.py` (it reads env; config zone). Deferred: `earnings_agents/progress.py` (imports the earnings CLI: interface) → C13; `agent/memory.py` split → S3.13; `shared/run_report.py` split → S3.14 | INT, E2E, KB | mongomock vs real semantics | ∥ S3.6–S3.8 |
| [x] S3.6 | `I/sec/{rate_limiter,url_detector,ticker_resolver,submissions,edgar}`, `I/documents/{http_fetch,html,browser_fetch,mda}`; 3 env-reading files listed in the layer-rule exceptions until C1. Deferred: `earnings_agents/registry.py` (merges into `ticker_resolver`, C11) | INT (SEC fake http), UNIT | rate-limiter singleton identity | ∥ S3.5, S3.7, S3.8 |
| **STOP 2** | | | | |
| [x] S3.7 | `I/xbrl/{parser,presentation,sec_data_extractors,dimensional_extractor,dimensional_filters,dimensional_context_filters,statement_processor,transformers,data_transformers}` + offline tiny 10-K golden extraction & presentation snapshots (`test_xbrl_extraction_golden.py`) | UNIT sec_processing, API, XBRL golden | 22% coverage → offline golden extraction snapshot added first | ∥ S3.5, S3.6, S3.8 |
| [x] S3.8 | `I/verification/sec_html_gate.py` (move only, byte-identical, zero edits; 11 importer files rewritten) | UNIT gate tests (Chromium), API | the gate (risk #1) — move only, zero edits | ∥ S3.5–S3.7 |
| [x] S3.9 | `I/llm/{filings_llm,earnings_llm}.py`, `I/observability/{error_handling,logging,normalization_logging,run_logger,audit_log,session_ledger,run_log_file}.py`, `H/tracing/hooks.py` (2 env-reading files listed in `TEMPORARY_EXCEPTIONS` until C1/C8) | LOOP, CTX, KB-9/10, creds tests | provider defaults | — |
| **STOP 3** (provider layer) | | | | |
| [x] S3.10 | `H/loop/{filings_loop,earnings_loop}.py` moved byte-identical (4 pre-existing `infrastructure.{config,llm}` edges in `.importlinter` `ignore_imports` until C1/C5/C7; 2 `SystemMessage` calls in `TEMPORARY_EXCEPTIONS` until C7) | LOOP, CTX, KB-12/13 | patch targets in tests (aliases keep them) | — |
| **STOP 4** (agent loop) | | | | |
| [x] S3.11 | `A/normalization/{service,quarterly,comparative,companyfacts,duplicate_prevention,restatements/{backfill,evidence,revision_tracker}}` + `I/observability/normalization_progress.py` (alias stubs stay in `data-normalization-service` until S3.17 removes stubs and folds `normalization/tests`; pre-existing infra/I/O edges & 2 env reads recorded in Stage 3 ratchets) | UNIT normalization, INT, KB-7 | double-import removal changes class identity → that is the fix ARCH-3; verify no `isinstance` across copies | — |
| [x] S3.12 | `A/filings/*` (steps, agents, tools, state, pipeline, company_pipeline, batch); fake ADK runner & recovery → `H/orchestration/{legacy_runner,legacy_builtin_tools,recovery}.py`; `tools/guidance_tools.py` → `H/tools/documents.py` (pre-existing infra edges & 2 env reads in Stage 3 ratchets) | E2E filing graph, CTX FA goldens, TOOLS, UNIT agent | hierarchy circular import | ∥ S3.13 (different files; rebase at merge) |
| [x] S3.13 | `A/earnings/*` (19 modules: state, pipeline on LangGraph unchanged, backfill, q4, agents/{extraction,period,indexer}, prompts, tools, industry, memory, deaccumulate, derive, steps/*); added 4th import-linter contract (filings ⊥ earnings, 1 pre-existing ignored edge) | E2E earnings worker, CTX EA goldens, TOOLS, UNIT earnings, EVAL | EA function-level import cycle | ∥ S3.12 |
| **STOP 5** | | | | |
| [x] S3.14 | `A/guidance/extraction.py`, `A/company_profile/agent.py`, `A/reporting/run_report.py`, `A/xbrl_ingest/q4.py`, `application/ports.py` (11 runtime-checkable Protocols + 13 tests). Deferred: splitting `SECDataScraperApp` out of `sec_scraper_cli.py` → Stage 4 (moves whole into `interface/cli/` in S3.15 so coverage floor & baselines stay intact, D-36) | UNIT, E2E xbrl worker, CLI | god class split = move of the class only | — |
| [x] S3.15 | `X/cli/{progress_ui,filings_presenter,filings_cli,sec_scraper,earnings,earnings_backfill,earnings_failures,earnings_ui}.py`, `X/workers/{earnings_worker,xbrl_worker,run_all}.py`, `X/scripts/backfill_guidance_period_type.py`, `X/composition.py`; `pyproject.toml` console scripts → `gotham.interface.*` (names unchanged) | CLI goldens, E2E workers | entry points in Dockerfile CMD | — |
| [x] S3.16 | Deleted 13 grep-verified dead modules + 1 test-only test (`cli/main.py`, `data_access/mongodb_repositories.py`, `database/{config/schema_base,repositories/repositories}.py`, `db/mongo/repositories.py`, `core/{filing_processor,extractors/dimensional_standardizer,extractors/fact_identifier}.py`, `utilities/{sec_filing_classifier,logging/filing_failure_logger}.py`, `filings_agent/agent/number_utils.py`, `normalization/{main,src/data_normalization_service/cli}.py`); kept `earnings_agents/nodes/detect.py`, `tracker.py`, `taxonomy.py` (still imported by live code, D-38) | all; coverage floor re-check (deleting dead code raises %) | "dead" code actually reachable → grep + coverage evidence per deletion | — |
| **STOP 6** | | | | |
| [x] S3.17 | Removed all 147 alias stubs, 6 retired shims, 30 empty legacy `__init__.py`s, `gotham._compat`, and `tests/support/moves.py`; rewrote 151 test/source files to `gotham.*`; re-keyed 37 API goldens; turned on 5th import-linter contract `no-legacy-imports` (3 ignored top-level edges for the 5 Stage-4-held-back modules, D-39) | all | missed importer → alias removal fails loudly | — |

### Stage 4 — centralize duplicates (one commit per concern; behavior proven unchanged)
STOP after every 3, and after C5, C6, C7, C8 (provider/loop/context).

| Step | Concern | Proof of no behavior change | Parallel |
|---|---|---|---|
| [x] C1 | Config → `Settings` (`infrastructure/config/settings.py`: `SecretStr` secrets, `profile="filings"\|"earnings"` defaults, `env_bool`/`env_str`); `filings.py`/`earnings.py` delegated to `Settings`; removed 5 infrastructure `TEMPORARY_EXCEPTIONS` (`mda`, `edgar`, `ticker_resolver`, `audit_log`, `session_ledger`) | `tests/unit/infrastructure/test_settings.py` (21 tests written first) + `test_config_env_lookup.py` | ∥ C2, C3, C4 |
| [x] C2 | Logging bootstrap unified in `infrastructure/observability/logging.py::configure()` (exposed via `interface/composition.py::configure_logging`); merged `get_status_logger`/`StatusLoggingHandler` from `normalization_logging.py` and deleted duplicate `normalization_logging.py` | `tests/unit/infrastructure/test_logging_bootstrap.py` (handler snapshot tests) | ∥ C1, C3, C4 |
| [x] C3 | SEC HTTP: `infrastructure/sec/http.py::SecHttpClient` (shared `_global_rate_limiter`, retry on 429/5xx/network errors, per-caller UA kept); retired duplicate `_TokenBucket` in `edgar.py` so both pipelines share one rate limiter | `tests/integration/test_sec_http_client.py` (FakeHttp request-sequence tests) | ∥ |
| **STOP** | | | |
| [x] C4 | Mongo/Redis client factory (`infrastructure/storage/mongo/client.py`, `infrastructure/storage/redis/client.py`), DB name from `Settings` (KB-6 behavior kept, fixed in Stage 5); migrated `earnings_docs`, `earnings_values`, `filings_guidance`, `guidance_store`, `validation_reports`, `ticker_resolver`, `config/mongodb.py`, `redis/queue.py`, `application/earnings/q4.py` | `tests/unit/infrastructure/test_storage_clients.py` + INT + KB-6 test | ∥ C1–C3 |
| [x] C5 | **LLM providers → ADK `BaseLlm` adapters** (`infrastructure/llm/{litellm_models,gemini,rate_limit,cache,factory}.py`) + model registry (`harness/models/registry.py`); deleted duplicate `filings_llm.py`/`earnings_llm.py` | `tests/unit/infrastructure/test_llm_providers.py` + `test_llm_wiring.py` + `test_sec_http_and_credentials.py` + LOOP on both + `make eval` | — |
| **STOP** (provider) | | | |
| [x] C6 | Tool execution → `H/tools` registry/schema/permissions(all `read` or current behavior)/caps/sandbox/documents. Done: `registry.py`, `caps.py`, `sandbox.py`, `documents.py` helpers, `permissions.py` (declared; memory tools `write`); `schema.py` → C7 (D-48…D-51) | TOOLS schema goldens unchanged; LOOP cap tests; calculator + document-tool reply goldens recorded first | — |
| **STOP** (tools/context) | | | |
| [x] C7 | **Agent loop → ADK `LlmAgent` + `LoopPolicy` callbacks**; prompts rendered by `H/context/assembly.py`. Done: `H/context/assembly.py`, `H/loop/{agent,policies}.py`, loop policies in `filings_loop.py`/`earnings_loop.py`, legacy bodies deleted; `H/tools/schema.py` → C8 (D-52…D-54) | LOOP suite parametrized over legacy vs ADK engine (both green before legacy is deleted); CTX prompt goldens byte-identical; EVAL replay identical | — |
| **STOP** (loop/context) | | | |
| [x] C8 | **Orchestration → ADK `SequentialAgent`/`ParallelAgent` steps**; earnings state-schema filtering reproduced explicitly (keeps KB-4 until Stage 5); delete LangGraph pipeline, legacy runner, `session.py` ledger → ADK SessionService adapter; drop `langgraph`, `langchain*` deps. Done: `H/orchestration/workflow.py`, legacy runner deleted, provider goldens, `H/tools/schema.py`, `H/models/messages.py`, `I/llm/clients.py`, `langgraph`/`langchain*` dropped (D-55…D-60). C8c done: `I/observability/jsonl_session_service.py` (D-135) | E2E (all), UNIT graph tests, KB-4, KB-21 (session leak still pinned) | — |
| **STOP** | | | |
| [x] C9 | Validation/parsing: one `parse_llm_json` (per-caller quirks as options, KB-15 kept). Done: `H/models/llm_json.py`, 8 callers (D-61) | unit table of every caller's old outputs | ∥ C10, C11 |
| [x] C10 | Error handling: typed errors; classification mapping reproduces today's retry/escalate outcomes (KB-16/18 kept). Done: typed at source, rules in `H/orchestration/failure_rules.py`; type-based decisions wait for Stage 5 (D-62) | KB-16/18, worker tests | ∥ |
| [x] C11 | Constants, periods, tickers, concept aliases, CIK/label helpers (DUP-13–18). Done: exact copies merged, differing rules pinned and listed for Stage 5 (D-63–D-66) | FP goldens, UNIT | ∥ |
| **STOP** | | | |
| [x] C12 | Credentials ("auth"): keys/UA only via Settings; no other reads of `*_API_KEY`. Done: env exceptions empty, contract `tests/architecture/test_credential_reads.py` (D-67, D-68) | creds integration tests; grep contract | — |
| [x] C13 | Redis progress publishers + worker base (DUP-11). Done: D-69 | E2E workers, pubsub event goldens | ∥ C14 |
| [x] C14 | Deaccumulation/Q4 single implementations (gate behavior kept). Done: one arithmetic in `D/earnings/deaccumulate.py`; differing rules listed for Stage 5 (D-70) | KB-2/KB-7, UNIT quarterly | ∥ C13 |
| **STOP** | | | |

### Stage 5 — harness fixes (section 4 table; one "behavior change" commit each)
Order: safety/data-loss first — SEC-3, SEC-2, EA-2→EA-1, FA-1, FA-2, EA-3, HAR-3, FA-3, SH-2, SH-3 →
measurement — OBS-1, OBS-2, OBS-3, EVAL-1 → harness — HAR-1, HAR-2, HAR-4, HAR-6, HAR-7, HAR-8, HAR-9,
HAR-10, HAR-15, HAR-16, HAR-17, HAR-11, HAR-12, HAR-13, HAR-14 → EA-6, SEC-1, SEC-4, SEC-5, SEC-6,
CONC-1…4, OBS-4, OBS-5, FA-5, EVAL-2, SH-1 (after owner decision D3), plus KB-6/8/9/10/11/14/17/19/22/23/24 fixes.
Each: failing test first (flip the matching `test_kb*`), fix in the planned module, `make check` + `make eval`,
before/after in `decisions.md`. Parallel worktrees: fixes in disjoint modules (e.g. SEC-2 ∥ FA-1 ∥ OBS-4).
**STOP** with the before/after table.

### Stage 6 — cloud readiness: **SKIPPED** (owner decision D-17, 2026-12-05)
Not done: Dockerfile/compose rewrite, stateless-service storage, container sandboxing, health
endpoints, JSON logs, OTel exporter, graceful shutdown, Mongo migrations, CD Make targets.
The ports from Stages 3–4 (`FileStore`, sessions, `Settings`) keep this possible later; revisit only
on a new owner request.

### Stage 7 — final self-review
Mapping table fully resolved; no duplicates; import-linter + no cycles (`lint-imports`, `pydeps --cycles`);
only `I/llm` calls models, only `H/context` builds prompts (AST test); dead code/deps (`deptry`, vulture);
naming; coverage ≥ floor, nothing skipped/commented; AGENTS/CLAUDE/GEMINI consistent; `make check` green.
Findings listed by severity; fix only approved ones.

## 6. Open owner decisions (recorded in decisions.md when reached; do not block Stages 2–4)
- D3 (before SH-1): policy for HTML-recovered values and displayed sign.
- D4 (before S3.16): delete `companyfacts_reconciliation` (DEAD-9) or keep.
- D5 (before EA-2/EA-1): which deletes are allowed in default (non-replace) paths.
- D6 (before Stage 5 NS-1): derived values (deaccumulation/Q4) — keep rejecting or design verified derivation.

## 7. Key risks
1. **ADK prompt injection of its own text** (agent name/description, transfer instructions) would change
   the exact prompts → mitigated by configuring `LlmAgent` with no sub-agents/transfer and a custom
   instruction provider; CTX goldens must stay byte-identical or the diff is brought to the owner.
2. **LiteLLM vs LangChain HTTP behavior** (timeouts, retries, JSON mode) → C5 request-level goldens.
3. **LangGraph state-key dropping** currently hides KB-4 (replace not wired) → reproduced explicitly
   in C8; only fixed in Stage 5 together with EA-2 (otherwise replace would start deleting official rows).
4. **Packaging/Docker** (src layout, entry points) → S3.1 + S3.15 rebuild the image and run E2E.
5. **Gate (`sec_html_sign`)** → move-only in Stage 3; changes only in Stage 5 with owner policy.

## Verification (every step)
`make check` (format, lint, typecheck, hermetic tests + coverage floor, integration with Docker, e2e,
security) + `make lint-imports` (from Stage 2) + `make eval` for any step touching agents/prompts.
Real output is pasted into `docs/refactor/progress.md`; STOP reports include `make check` tail and
coverage vs floor (`make coverage`).

## After approval (immediately)
1. Save this file verbatim as `docs/refactor/02-plan.md`.
2. Ask the owner to complete S0 (commit/merge `test-foundation`) or confirm I should commit it.
3. Begin Stage 2.
