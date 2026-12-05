# 01 — Repository audit (code hygiene + harness design)

- **Date:** 2026-12-05
- **Commit audited:** `f94e03c` (`main`)
- **Scope:** the whole `gotham` repo, about 93k lines of Python including tests.
- **Mode:** read-only. No source files were changed; this document is the only output.

## Method

The repo was audited in five parallel passes:

1. the original SEC scraper (v9): `sec_scraper_cli.py`, `core/`, `api/`, `cli/`, `database/`, `db/`, `data_access/`, `utilities/`, `workers/`, and the root scripts
2. `filings_agent/` and `main_filing_agent.py`
3. `earnings_agents/`, compared with the sibling repo `../earning_agent`
4. `normalization/` and `shared/`
5. tests, environment, dependencies and tooling

The passes used git history, grep-based import graphs, AST measurement of function sizes and exception handlers, import smoke tests, and an offline pytest run with coverage. They also ran ruff (`--isolated`, default rules) and pyright with the repo config. Every claim cites `file:line`.

The highest-impact claims were re-checked by hand. They are marked **[verified]**. Claims marked *(speculative)* are inferences that were not proven by execution.

**Abbreviations:**
- `NS/` = `normalization/src/data_normalization_service/`
- `FA/` = `filings_agent/`
- `EA/` = `earnings_agents/`

> ⚠️ **Side effects of this audit, for the record**
> - The test run created 8 log files in the gitignored `logs/` folder (`0084…0091-*.log`).
> - The test run executed `tests/unit/normalization/test_value_write_identity.py`, which loads `.env`, connects to the configured `MONGODB_URI`, and creates and drops the database `filings_agent_dedup_regression` (lines 315-332 and 436). It ran 3 times. See TST-2.
> - A stray empty `normalization/.venv` already existed before this audit.

---

## Executive summary: the 12 issues to act on first

| # | Sev | Issue | ID |
|---|---|---|---|
| 1 | **Critical** | `--replace`/`--upsert` are not wired up in the earnings CLI or worker: the code sets `state["replace"]`, but the nodes read `force_replace`. **[verified]** Once it is wired up, the dormant hard-replace path deletes first, deletes official 10-K/10-Q rows, and is not atomic. | EA-1, EA-2 |
| 2 | **Critical** | `--fix-hierarchy` applies LLM-decided merges and deletes straight to Mongo. There is no dry-run, validator, approval or transaction. | FA-1 |
| 3 | **Critical** | The required test gate is red: 14 deterministic failures in `uv run pytest`. | TST-1 |
| 4 | **High** | The XBRL CLI hardcodes the `normalize_data` DB for its dedup checks and `--replace` `delete_many`, while writes go to `DATABASE_NAME`. **[verified]** A staging run on a shared URI would delete prod rows. | CORE-1 |
| 5 | **High** | A unit test connects to the developer's real MongoDB from `.env` and drops a database. The "offline" marker filter selects every test. | TST-2, TST-3 |
| 6 | **High** | The SEC verification gate has a weaker second path for "HTML-recovered" values: fuzzy label match, guessed scale, first match wins, and a self-declared source. | SH-1 |
| 7 | **High** | Quarterly deaccumulation is always rejected by the gate, but the CLI still prints "✓ deaccumulated". **[verified]** 270 dead lines and 6 stale tests. | NS-1 |
| 8 | **High** | No token budget, compaction or cost limit in either agent loop. `OLLAMA_NUM_CTX` defaults to 4096, which is smaller than the system prompts. | HAR-1, HAR-2 |
| 9 | **High** | Filing, PDF and `--url` text flows into prompts with no untrusted framing. Earnings memory tools persist model-written "facts" into later prompts. The agent-loop verifier can be bypassed with a text-only reply. | SEC-1, EA-6, HAR-4 |
| 10 | **High** | SSRF (`--url`/`filing_url`) and path traversal plus `unlink` (`temporary_filing_id`) in the earnings worker. | SEC-2, SEC-3 |
| 11 | **High** | Memory leak in long-running XBRL workers: the cached ADK-style runner keeps every session, state snapshot and HTML artifact. **[verified]** | FA-3 |
| 12 | **High** | Layering is circular. `normalization` imports `filings_agent`/`core`/`utilities`/`shared`. `shared` imports both pipelines. `filings_agent` imports normalization under a second module path, so it is loaded twice. | ARCH-1..4 |

There are also **12 ruff F821 undefined names**, which are likely real runtime bugs (TOOL-2). Phantom config flags look like kill switches but do nothing, including the test-suite LLM guard **[verified]** (FA-5).

---

# A. Code hygiene

## A1. Structure and origin

Git history starts at `e636e44` "Initial commit" (2026-06-20), so the history from before the merge is lost. Where each part came from was inferred from first commits and commit messages.

| Origin | When | Folders / files |
|---|---|---|
| **Project 1: SEC data scraper v9** (XBRL → Mongo) | `e636e44`, 2026-06-20 | `sec_scraper_cli.py`, `core/`, `api/`, `database/`, `data_access/`, `utilities/`, `run_tests.py`, and `normalization/` (vendored as the separate package `data-normalization-service`) |
| **Agentic layer on top of v9** (in-repo rewrite) | `9cb9c70` / `5f0e0ac`, 2026-09-24/25 | `filings_agent/`, `main_filing_agent.py`, `cli/`, `db/`, `workers/`, and root shims `worker_10kq.py`, `redis_worker.py`, `redis_queue.py`. `filings_agent` was moved from LangGraph to a home-grown "ADK" layer in `a81a9e8` (2026-11-16). |
| **Project 2: `earning_agent`** (8-K/6-K/PDF earnings extraction; sibling repo `../earning_agent` still exists) | merged in `debd3e8`, 2026-11-23 | `earnings_agents/`, `scripts/`, `docker/chrome-seccomp.json` (later) |
| **DRY refactor after the merge** | `aefc384`, 2026-11-23 | Created `shared/` (guidance, hooks; later run_logger, run_report, company_profile, `sec_html_sign`). Turned old v9 modules into `import *` shims, which is where the `db/` / `database/` / `data_access/` triple comes from. |

### Module map

| Path | What it does | State |
|---|---|---|
| `sec_scraper_cli.py` (4,396 lines) | `uv run main` / `load-statement`. `SECDataScraperApp` god class (2,719 lines, 48 methods), 865-line `main()`, earnings dispatch, mixed-forms runner | Live; 48 commits, the most-churned file |
| `core/extractors` | Arelle XBRL parsing (`xbrl_parser.py` 4,250 lines), dimensional extraction, presentation tree, period extraction | Live; about 25% dead (CORE-D2) |
| `core/processors` | Arelle tree → flat rows (`statement_processor.py`), `q4_calculator.py` (writes to Mongo), `derived_concepts.py` | Live; about 320 dead lines |
| `core/transformers` | Company, filing and financial transformers | Partly pass-through or dead |
| `api/sec_client.py` | SEC submissions, companyfacts, HTML download to disk | Live; also reads DB (ARCH-6) |
| `cli/` | `forms.py` (form/statement parsing, shared with earnings), `progress.py` (Rich UI), `main.py` (stub subcommands) | `main.py` is a dead stub |
| `database/` | `DatabaseConfig` (live), repositories (dead), dimensional config (test-only) | Mostly dead |
| `db/` | `redis/queue.py` `ReliableQueue` (live); `mongo/repositories.py` | `mongo/repositories.py` is **broken**: ImportError on import |
| `data_access/` | 2-line `import *` shim | Dead |
| `utilities/` | `helpers/period_utils.py` (core fiscal/period logic, 17 importers), ticker resolver, rate limiter, SEC URL detector, logging | Live; `filters/`, `validation/` and `logging/` are dead shims |
| `workers/` | `queue_worker.py` (10-K/Q Redis consumer), `run_all.py` (supervisor that starts both workers) | Live; 8% coverage |
| `filings_agent/` (13,953 lines) | Per-filing XBRL pipeline: fetch → xbrl_extract → normalize → breakdowns → validate → hierarchy_agent → decide → persist → guidance. Company stage. LLM agents for hierarchy, guidance, decide, breakdowns, html_extract and fix_hierarchy | Live; fake-ADK layer, dead prompts |
| `earnings_agents/` (15,685 lines) | LangGraph pipeline: fetch → detect_period → check → concepts → agent extraction → save → guidance → Q4. Redis worker, backfill, failures CLI | Live; most files byte-identical to `../earning_agent` |
| `normalization/` (13,931 lines) | Concept placement, value writing, restatements, quarterly service. `NS/services/normalization_service.py` is 4,298 lines | Live, but not actually separate (ARCH-1); has its own dead CLI |
| `shared/` (5,146 lines) | `sec_html_sign.py` (**the mandatory SEC verification gate**, 1,457 lines), guidance, guidance_store, hooks, run_logger, run_report, company_profile (an LLM agent) | Live; imports both pipelines (ARCH-2) |
| `scripts/` | Earnings/guidance backfill and staging pilot | Live, from earning_agent |

## A2. Duplicated logic

| ID | Sev | Duplicate | Evidence | Fix |
|---|---|---|---|---|
| DUP-1 | High | **Two LLM provider layers that have drifted apart.** `FA/llm.py` (575 lines) vs `EA/llm.py` (479 lines). The Groq rate-limiter deadlock and the diskcache pooling were fixed only in FA. | `FA/llm.py:80-151` vs `EA/llm.py:75-112,136-140` | One `shared/llm.py` with per-pipeline config injection |
| DUP-2 | Medium | **Two agent loops** (`FA/agent/loop.py`, 499 lines; `EA/agent/loop.py`, 625 lines; about 870 lines differ). Both have `AgentProviderError`, `_TOOL_RESULT_CAPS` and the finalize pattern. | — | One loop with pluggable stop and parse policies |
| DUP-3 | Medium | **Two config modules** (304-line diff). Model resolution differs: EA hardcodes default model ids, FA requires `MODEL_NAME`. The bool-env idiom is copied 9 times with different truthy sets. | `FA/config.py:63-68,93-160`; `EA/config.py:12,20,30,45` | One typed settings module (pydantic-settings) and an `env_bool()` helper |
| DUP-4 | Medium | **LLM JSON-output parsing, 5 or more copies.** The `derive.py` regex is broken (it matches a literal backslash). | `FA/agent/loop.py:119-144`; `EA/agent/loop.py:150`; `EA/agent/period.py:272-279`; `EA/agent/indexer.py:79`; `EA/agent/pipeline.py:163-171`; `EA/agent/derive.py:852-861`; `shared/company_profile.py:327` | One `parse_llm_json()` with tests; prefer structured output |
| DUP-5 | Medium | **MD&A/document navigation tools, 3 copies** (`get_document_info`, `read_lines`, `search`/`grep`). | `FA/tools/guidance_tools.py:28-104`; `EA/agent/tools.py:142,282,308`; `shared/company_profile.py:495-582` | One document-tools module |
| DUP-6 | High | **SEC User-Agent hardcoded in 9 or more places with 5 different strings.** Only 2 places read `SEC_USER_AGENT`. Arelle fetches with its own default UA. | `"statements@colab.net"`: `api/sec_client.py:57`, `utilities/sec_url_detector.py:55`, `utilities/helpers/ticker_resolver.py:23`, `shared/sec_html_sign.py:659`. `"earning-agents …@truegrids.com"`: `EA/registry.py:24`, `EA/integrations/{edgar.py:40,http.py:27,playwright.py:15}`. `"…contact@example.com"`: `core/processors/statement_processor.py:1183`. `"TrueGridsGotham/1.0"`: `shared/company_profile.py:37`. A Mozilla UA: `:388` | One required `SEC_USER_AGENT` setting, also passed to Arelle |
| DUP-7 | High | **SEC rate limiting is per process and bypassed.** There are two 8 req/s token buckets (`utilities/sec_rate_limiter.py:12-39`, `EA/integrations/edgar.py:232`). `workers/run_all.py:67-86` runs both workers as separate processes, so the container makes about 16 req/s against SEC's 10 req/s limit. These bypass the limiter entirely: Arelle remote loads (`xbrl_parser.py:340-369`), urllib3 retries (`sec_url_detector.py:73-82`), `EA/nodes/fetch.py:353` exhibit fetches, and `shared/company_profile.py:248,385,1126,1242`. | as listed | One `SecHttpClient` (Session + Retry + shared limiter + UA). Back the limiter with Redis for multi-process and multi-pod use. |
| DUP-8 | High | **Three SEC retry strategies.** `SECAPIClient` does not retry 429/5xx and returns `None` (`api/sec_client.py:108-130`). `sec_url_detector` uses urllib3 Retry but skips it silently if setup fails (`:66-85`). EA has hand-written retry (`edgar.py:234-250`). Arelle has a sleep loop (`xbrl_parser.py:340-369`). | as listed | Same as DUP-7 |
| DUP-9 | Medium | **About 20 `MongoClient(` creation sites.** Several create a new client per call and never close it. One `SECDataScraperApp` opens 3 or more. | `sec_scraper_cli.py:151,538,4178`; `database/config/mongodb_config.py:28`; `workers/queue_worker.py:59,111`; `utilities/helpers/ticker_resolver.py:67`; `shared/{run_report.py:105,guidance_store.py:50}`; `FA/{reports.py:100,integrations/guidance.py:28}`; `EA/integrations/{mongo,normalize,q4}.py`; `EA/cli/{worker.py:85,earnings.py:115}`; `NS/database/database.py:44,56` (×5 per service) | One process-wide client factory in the chosen DB layer, injected |
| DUP-10 | High | **DB name resolved 6 or more ways.** `DATABASE_NAME` required (`database/config/mongodb_config.py:18`). Default `"normalize_data"` (`FA/config.py:23`, `ticker_resolver.py:66`, `queue_worker.py:58,107`). `NORMALIZE_DB_NAME` → `DATABASE_NAME` (`EA/config.py:51`). The earnings worker reads `DATABASE_NAME` while EA's data writes use `NORMALIZE_DB_NAME` (`EA/cli/worker.py:80-81`). Hardcoded `'normalize_data'` (`sec_scraper_cli.py:152`, see CORE-1). | as listed | One setting; fail fast if it is missing |
| DUP-11 | Medium | **Redis client creation copied 7 times.** Progress publisher and heartbeat duplicated. Worker helpers (`_update_load_request_status`, `_parse_args`, `_make_client`, pop loop) duplicated. | `db/redis/queue.py:17-24`, `workers/queue_worker.py:96-117,371-540`, `EA/cli/worker.py:70-92,483-600`, `worker_progress.py:41-146` vs `EA/progress.py:61-300`, `EA/integrations/redis.py:12-18`, `workers/run_all.py:47` | `shared/progress.py` and a `shared/worker_base.py` |
| DUP-12 | Medium | **Cash-flow deaccumulation implemented in 5 places; Q4 derivation in 3.** | `sec_scraper_cli.py:301,336`; `NS/services/quarterly_service.py:897`; `FA/nodes/company.py`; `EA/agent/deaccumulate.py:370`; `EA/agent/tools.py:883`. Q4: `core/processors/q4_calculator.py:39`, `EA/integrations/q4.py:432`, `sec_scraper_cli.py:254` | Pick one. Most of them are blocked by the gate anyway (NS-1). |
| DUP-13 | Medium | **Constants duplicated:** 4 statement-name maps, 8 or more form-type sets, and `_is_annual_form_type` re-implemented 3 times. | `cli/forms.py:61-103`; `core/extractors/sec_presentation_extractor.py:21-37`; `core/processors/statement_processor.py:231`; `EA/agent/derive.py:615`; `api/sec_client.py:22-23`; `utilities/helpers/period_utils.py:15-18`; `NS/services/{normalization_service.py:39-44,quarterly_service.py:34-38}`; `shared/sec_html_sign.py:1005`; `workers/queue_worker.py:33-43`; `shared/run_report.py:28` | One `shared/constants.py` (forms, statements) |
| DUP-14 | Medium | **Period and fiscal logic duplicated.** | `utilities/helpers/period_selectors.py:98-183` vs `period_utils.py:168,185`; `core/transformers/advanced_transformers.py:462-488`; `NS/…/normalization_service.py:2881-3040` (dead; wrong for non-December fiscal years) | Use `period_utils` / `FiscalYearCalculator` only |
| DUP-15 | Medium | **Ticker/CIK resolution done 5 ways.** One version has a hardcoded CIK dict with likely-wrong entries. | `utilities/helpers/ticker_resolver.py`; `EA/registry.py:22-68`; `api/sec_client.py:72-85`; `workers/queue_worker.py:46-67`; `core/processors/statement_processor.py:1457-1481` (dead) | One resolver |
| DUP-16 | Medium | **Logging setup in 4 or more places.** `NS/core/logging_config.py:86-89` removes all root handlers. `EA/cli/worker.py:42` uses `basicConfig(force=True)`. | `utilities/helpers/logger_config.py:32-253`; `shared/run_logger.py:108`; `EA/cli/earnings.py:27,895`; `main_filing_agent.py:320` | Configure logging once, at entry points only |
| DUP-17 | Medium | **Concept alias lists** (`SalesRevenueNet` etc.) in more than 10 files. | `NS/core/concept_canonicalization.py`; `shared/sec_html_sign.py:1230-1272`; `core/processors/{statement_processor,derived_concepts}.py`; `FA/tools/{hierarchy_tools,xbrl_tools}.py`; `FA/validation/*`; `sec_scraper_cli.py` | One concept registry |
| DUP-18 | Low | Arelle warning filter and logger silencing copied verbatim. Polluted-path regex copied. CIK normalization in 5 places. Label cleaning in 3. | `core/extractors/xbrl_parser.py:19-41,128-134` vs `utilities/sec_url_detector.py:18-40,777-783`; `NS/database/database.py:18-26` vs `EA/integrations/normalize.py:226`; `shared/{guidance_store.py:199,205,run_report.py:32,company_profile.py:107}` | Consolidate |
| DUP-19 | Low | **Duplicate tests:** `tests/unit/normalization/test_config.py` is byte-identical to `normalization/tests/unit/test_config.py`. The two `test_sync_behavior.py` copies have drifted. | — | Keep one location |
| DUP-20 | Medium | **The sibling repo `../earning_agent` still holds the same code.** 25 or more files are byte-identical, so fixes can land in the wrong copy. | `diff` against `../earning_agent/src/earnings_agents/` | Archive the sibling repo |

## A3. Naming and conventions

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| NAM-1 | High | **Three persistence packages.** In `db/`, only Redis works; its Mongo shim is broken. In `database/`, only `DatabaseConfig` is live. `data_access/` is a dead shim. | `db/mongo/repositories.py:7`; `database/repositories/repositories.py`; `data_access/mongodb_repositories.py:1-2` | Make `db/` canonical: move `DatabaseConfig` into `db/mongo/` and delete the rest. Record this in `decisions.md`, which closes the AGENTS.md TODO. |
| NAM-2 | Medium | **Normalization sub-packages collide with root packages** (`core/`, `database/`, `utils/` vs root `core/`, `database/`, `utilities/`). `from core.processors…` (root) sits next to `from ..core.models` (package). | `NS/services/normalization_service.py:426` | Rename the package internals, or stop importing root packages |
| NAM-3 | Medium | **The "ADK" layer is a home-grown imitation.** Native `google.adk` and `LiteLlm` objects are built but never used. Docstrings still say "LangGraph". | `FA/adk/harness.py:16-17,53-70,360`; `FA/adk/builtin_tools.py:66,114`; `FA/__init__.py:1`; `main_filing_agent.py:4-6`; `sec_scraper_cli.py:181` | Rename it to what it is (a sequential runner) or delete it |
| NAM-4 | Medium | **`cli/forms.py` is used as a shared library** by earnings and workers. | `EA/backfill.py:25`, `EA/cli/earnings.py:32`, `EA/cli/worker.py:36`, `workers/queue_worker.py:220` | Move it to `shared/forms.py` |
| NAM-5 | Medium | **Names that don't match what the module does.** `EA/registry.py` is a ticker cache, not a tool registry. `EA/agent/derive.py` is really 5 modules. `shared/sec_html_sign.py` is both the gate and a DOM snapshot tool for agents. `quarterly_service.py` holds `PeriodBasedFinancialCalculationService`. `FA/nodes/fix_hierarchy.py` is not a node. `utilities/helpers/` holds core domain logic. | — | Rename while splitting |
| NAM-6 | Medium | **Packaging lists are wrong.** `packages.find` includes a non-existent `services*` and omits `api*`/`database*`; `py-modules` omits `worker_progress`. This only works because the install is editable and `PYTHONPATH=/app`. | `pyproject.toml:55,58` | Fix the lists or move to a `src/gotham/` layout |
| NAM-7 | Low | Package `sec-data-scraper-v9` with description "Add your description here". Console script is just `main`. `earnings-run-once` is an alias of `earnings`. `earnings-8k-worker` also handles 6-K and PDF. | `pyproject.toml:2,4,41,45-46` | Rename |
| NAM-8 | Low | `--guidence-only` typo exposed in 4 CLIs, the README and tests. | `sec_scraper_cli.py:3538`; `main_filing_agent.py:306`; `EA/cli/earnings.py:820`; `EA/cli/backfill.py:103` | Hidden deprecated alias |
| NAM-9 | Low | Inconsistent statement-type strings (`cashflow`/`cash_flow`, `balancesheet`/`balance_sheets`). Private names imported across packages (`_coerce_number`, `_POLLUTED_PATH_RX`, `_global_rate_limiter`, `_canonical_*`). "Enhanced"/"Flexible"/"Advanced" prefixes. | `NS/…/quarterly_service.py:251,273,312`; `shared/guidance.py:44`; `shared/sec_html_sign.py:654` | Normalize names |
| NAM-10 | Low | Case-sensitivity bug: `RUN_LOGS_DIR` defaults to `logs`, while `EA/filelog.py:4-7` documents `Logs/`. These are different directories on Linux. | `EA/config.py:140` | Pick one |
| NAM-11 | Low | Stale docstrings and comments, including: `EA/llm.py:1-10` (says Ollama is the default; it is deepseek); `EA/config.py:117-120`; `EA/nodes/save.py:126-131` ("NO delete-before-write" — false); `FA/graph.py:7-9`; `FA/config.py:72-77,108-112`; `shared/hooks.py:1-13`; `NS/…/companyfacts_reconciliation.py:8,19`; the corrupted docstring with pasted code at `api/sec_client.py:44-53` | — | Fix while touching these files |

## A4. Dead code, unused files and dependencies, circular imports

### Dead code

These findings come from an AST import graph plus grep, including pyproject, Dockerfile and compose.

| ID | Sev | Item | Evidence |
|---|---|---|---|
| DEAD-1 | Medium | **`db/mongo/repositories.py` always raises `ImportError`.** `ProcessingLogRepository` has never existed. | `db/mongo/repositories.py:7` |
| DEAD-2 | Medium | **`xbrl_parser.py` lines 3183-4250**, about 1,070 lines of Excel/JSON export and a demo `__main__`; all 36 of the file's prints are here. Also `_extract_typed_dimensions_enhanced` (L1851) and `_extract_unit_measures` (L2919). | `core/extractors/xbrl_parser.py` |
| DEAD-3 | Medium | **`statement_processor.py` dead URL-discovery chain**, about 320 lines, including an un-rate-limited `requests.get` and a fake UA. | `core/processors/statement_processor.py:1094,1162-1481` |
| DEAD-4 | Medium | **Unused modules:** `database/repositories/repositories.py` (418 lines); `data_access/`; `core/extractors/{dimensional_standardizer,fact_identifier}.py`; `utilities/logging/filing_failure_logger.py`; `utilities/sec_filing_classifier.py` (test-only); `utilities/{filters,validation,logging}/*` shims; `redis_worker.py`; `redis_queue.py`. Two 0-byte files: `core/filing_processor.py`, `database/config/schema_base.py`. | grep importers = 0 |
| DEAD-5 | Medium | **`cli/main.py`** is not a script, and its subcommands are no-op stubs. | `cli/main.py:57-63` |
| DEAD-6 | Medium | **The normalization CLI (`normalize-data`) and `main.py` cannot work.** The README documents flags that don't exist; `SOURCE_DB_NAME` defaults to `""` (InvalidName); persist would raise without HTML. The source-DB `tracker.py` is 703 lines. | `NS/cli.py:71-72`; `NS/core/config.py:40,60`; `normalization/README.md:81-154` |
| DEAD-7 | Medium | **The taxonomy is dead.** 42 MB of `us-gaap-lab-*.xml` is tracked in git, and `utils/taxonomy.py` (249 lines) is unused: `taxonomy_manager = None` permanently. | `NS/services/normalization_service.py:109-110,1865` |
| DEAD-8 | Medium | **Dead normalization code**, about 1.5–2k lines: the cash-flow normalization chain (`normalization_service.py:2772-3040`), `normalize_data_without_quarterly` (L229), `_process_dimensional_data` (L3145), repository finders (`database.py:460-720`), `tracker.py:402-682`, about 14 functions in `utils/hierarchy.py`. Also 273 lines of `_save_period_data` after the gate rejection. | as listed |
| DEAD-9 | Medium | **`companyfacts_reconciliation`** still calls the SEC companyfacts API but can never insert anything. | `NS/…/companyfacts_reconciliation.py:372-377` |
| DEAD-10 | Medium | **Dead filings_agent code:** about 400 lines of `build_llm` text adapters and the Groq limiter (only `build_chat_llm` is used); `HIERARCHY_SYSTEM_PROMPT`, `CONCEPT_SYSTEM_PROMPT` and their finalize descriptions (about 200 lines, 0 importers); `agent/number_utils.py`; the empty `review/` package; ADK pieces used only by tests; the `load_memory` tool, which always returns empty; the stock-audit LLM path and the recovery judge, which no caller passes an LLM to; stale tool names in `_TOOL_RESULT_CAPS`; stale presenter labels; `if True:`. | `FA/llm.py:45-460`; `FA/agent/prompts.py:187-393`; `FA/nodes/stock_audit.py:265-298`; `FA/recovery.py`; `main_filing_agent.py:172,244,252`; `sec_scraper_cli.py:548-553,604-608`; `FA/agent/loop.py:33-46,161-180`; `FA/nodes/hierarchy_agent.py:1359` |
| DEAD-11 | Medium | **Dead earnings code:** `EA/integrations/mongo.py` (`upsert_earnings`, `find_existing`), which nothing writes to. So `earnings --skip-existing` never skips, and the **`earnings-failures` CLI reads a collection nobody writes**. Also `ast.ParenExpr` (doesn't exist on 3.12), unused params, and the legacy `nodes/detect.py`. | `EA/integrations/mongo.py:43,74`; `EA/cli/earnings.py:596-654`; `EA/cli/failures.py:25,114`; `EA/agent/tools.py:564`; `EA/agent/prompts.py:465-480` |
| DEAD-12 | Low | Unreferenced functions in `sec_scraper_cli.py` (`filter_latest_filings` L637, `update_company_statistics` L2680, `get_company_summary` L2747, `download_xbrl_file_if_needed` L2996), `api/sec_client.py:383,398`, `cli/progress.py:289-377`, `shared/company_profile.py:325,741`, `shared/sec_html_sign.py:765`, `shared/guidance.py:194`. `run_tests.py` is broken: it needs `pytest-cov`/`xdist`, which aren't installed, and points at an empty e2e folder. | — |
| DEAD-13 | Low | **Phantom config:** env.example names that no code reads (`SEC_WORKERS`, `CONCEPT_AGENT_*`, `CONCEPT_PROMOTION_ENABLED`, `SOURCE_GROUNDING`), plus unused FA config keys. See FA-5. | `env.example` |
| DEAD-14 | Low | `scripts/create_indexes.py` is referenced in the READMEs and `tracker.py:106` but doesn't exist. | — |

### Dependencies

| ID | Sev | Issue | Fix |
|---|---|---|---|
| DEP-1 | Medium | **Declared but never imported:** `streamlit`, `xlrd`, `langchain` (meta-package), `langchain-community`. `litellm` is only reached via the unused ADK path. `openpyxl` is only used by the dead export code. `diskcache` is dev-only. Root `pyproject.toml`. | Remove, or move to optional extras |
| DEP-2 | Medium | **Five overlapping LLM stacks:** LangChain wrappers, `langgraph` (EA only), `google-genai` (direct), `google-adk` + `litellm` (decorative), and transitive `openai`. | One provider abstraction (HAR-5) |
| DEP-3 | Low | **Imported but undeclared:** `numpy`, `soupsieve`, `urllib3`, `typing_extensions`, `pypdfium2`, `pytest-cov`, `pytest-xdist`. | Declare them |
| DEP-4 | High | **`normalization/pyproject.toml` doesn't describe the package.** It declares `pandas` (unused) but not `bs4`, `playwright`, `langchain`, or the root packages it imports. `requires-python` is `>=3.10` vs root `>=3.12`. The lock resolves **pandas 3.0.3** (a major release) under a `>=2.0` floor. | See ARCH-1. Pin `pandas<4` and test on 3.x. |
| DEP-5 | Low | `playwright>=1.44` floor is too low for `route_web_socket` (`shared/sec_html_sign.py:712`) *(speculative: version from memory)*. The arelle `DB`/`WebServer` extras are probably unneeded. | Raise the floor and trim the extras |

### Circular imports

No module-level cycles exist; every cross-package edge is a deferred import inside a function. There are, however, **package-level cycles that only show up at runtime**:

- `normalization` ↔ `filings_agent`/`core`/`utilities`/`shared`
- `shared` ↔ `filings_agent`/`earnings_agents`
- `cli` ↔ `sec_scraper_cli`
- `utilities` ↔ `core`, via `utilities/filters/dimensional_filters.py:2`
- Inside `earnings_agents`: `agent.{derive,period,tools,loop,memory,deaccumulate}` ↔ `integrations.normalize`. This is hidden by 90 function-level imports; the root cause is that `DetectedPeriod` lives in `agent/period.py`.
- `FA/nodes/hierarchy_agent` ↔ `FA/tools/hierarchy_tools`

See ARCH-1..4 for fixes.

## A5. Architecture problems

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| ARCH-1 | High | **`normalization/` is not separate.** It imports root `filings_agent` (validation, mda, `llm.build_llm`), `core` (q4_calculator, derived_concepts), `utilities` (period_utils, rate limiter) and `shared.sec_html_sign`. `restatement_backfill_service` takes the whole `SECDataScraperApp` and duck-types its private attributes. This contradicts AGENTS.md. | `NS/services/restatement_backfill_service.py:23,54-250,60-61,145-146`; `NS/…/restatement_evidence_engine.py:186,677`; `NS/…/normalization_service.py:426,662,2924`; `NS/…/quarterly_service.py:1138` | Either fold normalization into the app (stop pretending it is separate) or inject these as interfaces. Record the decision. |
| ARCH-2 | High | **`shared/` depends on both pipelines.** Importing `shared.guidance` loads about 914 modules and triggers `load_dotenv()`. | `shared/guidance.py:44-48` (imports `EA.agent.loop._coerce_number`, derive, period, config); `shared/guidance_store.py:34,48`; `shared/run_report.py:103`; `shared/company_profile.py:403,646,778,821` | Move the needed pieces (number coercion, agent loop, config) into `shared/` |
| ARCH-3 | High | **Normalization is loaded twice.** `filings_agent` imports it by file path as `normalization.src.data_normalization_service…`, which creates a second module copy (**verified by the auditor:** `is` → `False`, so class identity differs). This only works with cwd = repo root. | `FA/nodes/hierarchy_agent.py:791,1194`; `FA/nodes/html_extract_agent.py:76` | Use `data_normalization_service.*` only |
| ARCH-4 | Medium | **Cross-pipeline imports**, against the AGENTS.md rule. | `EA/graph.py:72` imports `FA.nodes.guidance`, so the guidance-only path uses FA's LLM config. `EA/integrations/normalize.py:892`. `EA/progress.py:54` (library imports CLI). | Move shared nodes into `shared/` |
| ARCH-5 | High | **The worker depends on the CLI module.** `workers/queue_worker.py:21` imports `SECDataScraperApp` from `sec_scraper_cli`, inheriting `load_dotenv`, a `./logs` file handler and a `sys.path` hack at import time. | `sec_scraper_cli.py:15-32` | Extract the app service into a package that both depend on |
| ARCH-6 | High | **Core writes to the DB.** `core/processors/q4_calculator.py:236,267,290` writes to Mongo and holds a gate call; it is imported by normalization and filings_agent. Core imports `api` (`statement_processor.py:124`). `api/sec_client.py:87-106` reads the DB. The CLI does raw DB writes (`sec_scraper_cli.py:460,813,1041,1499,1618`). | as listed | Put a repository layer in `db/`. Keep core pure and api HTTP-only. |
| ARCH-7 | Medium | **Hidden I/O in the persist path.** `persist_statement_bundle` → `_create_value_record` → `classify_revision(fetch_8k_body=True)` makes live SEC HTTP calls **and an LLM call by default** (`RESTATEMENT_LLM_VERIFY="1"`) in the middle of Mongo writes. `_build_bundle` is documented as PURE but calls derived_concepts. Values are verified twice (FA persist plus normalization persist, two verifiers). Kwargs are chosen by `inspect.signature` probing. | `NS/…/normalization_service.py:408-413,662-668,2051-2075`; `NS/…/restatement_evidence_engine.py:201-256,645-677`; `FA/nodes/persist.py:104-124,230-241` | Move classification out of the write transaction. Verify once and pass the result through. |
| ARCH-8 | Medium | **Mutable service state used as a side channel** (`_active_verifier`, `last_write_failures`, `last_restatements`, `_item_402_by_cik`). Not thread-safe *(speculative re: sharing)*. | `NS/…/normalization_service.py:667,673-674,936,1959` | Return results explicitly |
| ARCH-9 | Medium | **Destructive deletes in the "non-destructive" default path:** concept merge and promotion `delete_one`; the EA default stale-sweep (deletes 8-K rows not written this run); `FA/hierarchy_agent` repair `delete_many` with `except: pass`; `guidance_store` `delete_many`. These conflict with the AGENTS.md rule. | `NS/…/normalization_service.py:1723,1757,1818,3499-3533`; `EA/integrations/normalize.py:1078-1092`; `FA/nodes/hierarchy_agent.py:1123-1161` **[verified]**; `shared/guidance_store.py:438,475` | Inventory every delete. Either justify each in `decisions.md` or put it behind a flag. |

### God files and functions

Spans measured with AST.

| File | Size | Largest functions |
|---|---|---|
| `sec_scraper_cli.py` | 4,396 lines; `SECDataScraperApp` 2,719 lines | `main` 865; `process_financial_statements_enhanced` 395; `process_company` 278; `_run_mixed_forms_cli` 223; 67 `except` handlers; 114 prints |
| `core/extractors/xbrl_parser.py` | 4,250 lines; class 4,008 lines, 59 methods | `_build_hierarchy_tree` 283; `_extract_primary_period_from_contexts` 233; `_select_best_primary_fact` 227 |
| `NS/…/normalization_service.py` | class 4,234 lines, 65 methods | `persist_statement_bundle` 317; `_create_value_record` 309; `_create_dimensional_value_record` 287; `promote_concept` 281 |
| `EA/agent/pipeline.py` | — | `_run_extraction_pass` **1,123** (prompt assembly, the loop, gates, mapping, derivation all in one) |
| `EA/agent/tools.py` | — | `build_pi_tools` 914 (17 tools as closures over shared state) |
| `FA/tools/hierarchy_tools.py` | — | `build_unified_hierarchy_tools`, a single closure of about 1,040 lines |
| `FA/nodes/hierarchy_agent.py` | 1,789 lines | `hierarchy_agent_node` about 589; `_materialize` about 500 |
| `core/processors/statement_processor.py` | — | `_convert_arelle_hierarchy_to_flat_list` 425 |
| `shared/sec_html_sign.py` | 1,457 lines | Includes a 353-line JavaScript string literal; grew 2.5× in 2 days |

**Scattered config:** `os.getenv` and `load_dotenv` are called at import time in at least 5 modules (`sec_scraper_cli.py:20`, `FA/config.py:17`, `FA/mda.py:22`, `EA/config.py:7`, `main_filing_agent.py:46`). These calls search for `.env` relative to the current directory. `NS/core/config.py:16-31` loads a `.env` that doesn't exist. Many `localhost` defaults hide misconfiguration (ENV-5). **Fix:** one typed settings object, loaded once at the entry points.

## A6. Test inventory

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| TST-1 | **Critical** | **The suite is red.** `uv run pytest` gives **14 failed, 1057 passed, 2 skipped** (about 110 s). The failures are deterministic: identical across 2 full runs and an isolated rerun. Causes: tests not updated for the SEC gate (`SignVerificationError: SEC HTML is unavailable`, 9 tests incl. 6 deaccumulation tests — see NS-1); a fixture missing `filing_date` (`normalization_service.py:560`); `update_one` no longer called; amendment forms added to form selection (2 CLI tests); a DeepSeek timeout default of 240 vs 120 (env-dependent). `normalization/tests` passes on its own (46). | `tests/unit/normalization/*`, `tests/unit/agent/test_unified_earnings_cli.py`, `tests/unit/agent/test_llm_wiring.py` | Fix or rewrite the tests to match the gate policy, and record the policy in `decisions.md` |
| TST-2 | High | **A unit test uses the developer's real MongoDB.** It calls `load_dotenv(".env")`, connects to `MONGODB_URI`, then `drop_database("filings_agent_dedup_regression")` and inserts rows. It has no marker. | `tests/unit/normalization/test_value_write_identity.py:315-332,369-374,436` **[verified]** | Mark it `requires_database`, use `TEST_MONGODB_URI`, and exclude it by default |
| TST-3 | High | **The offline filter does nothing.** No test uses `requires_network` or `requires_database` (grep = 0 **[verified]**), so `-m "not requires_network …"` selects everything. The AGENTS.md command is misleading. The Chromium-based `test_sec_html_sign.py` is also unmarked. | `pytest.ini`; `tests/conftest.py` | Apply the markers; correct AGENTS.md |
| TST-4 | High | **The test-suite LLM guard does nothing.** `conftest.py:17-20` sets `HIERARCHY_AGENT_ENABLED=0`, which no code reads **[verified]**. Graph tests call `build_filing_graph` with no injected LLM. Modules call `load_dotenv()` at import, so the developer's `.env` (provider, keys, timeouts) leaks into tests. | `tests/conftest.py:17-24`; `tests/unit/agent/test_graph_skeleton.py:87-262` | Add an autouse fixture that makes `build_chat_llm` raise and clears `.env`-sourced variables |
| TST-5 | Medium | **Coverage is uneven.** Source coverage is about 50% overall: `filings_agent` 72%, `shared` 73%, `earnings_agents` 62%, `normalization` 50%, `sec_scraper_cli` 44%, `utilities` 36%, **`core` 22%**, **`database` 16%**, **`workers` 8%**. Zero test files import `workers`, `db`, `main_filing_agent`, `worker_progress` or `redis_queue`. Within normalization's own suite, `normalization_service` is at 19% and `restatement_evidence_engine` at 0%. | `--cov` run | Add a coverage floor at today's level and only ratchet it up. Prioritize `workers/` and `db/redis`. |
| TST-6 | Medium | **Inventory gaps.** Test counts: 467 earnings, 315 agent, 139 sec_processing, 111 normalization (root suite), 31 utils, 6 integration (2 live, skipped by default), **0 e2e**. `normalization/tests` is not in `testpaths`. Two test folders are empty (`tests/unit/{config,data_access}`). | `pytest.ini`; `tests/` | Add `normalization/tests` to `make test` |
| TST-7 | Low | **Flakiness is low.** Repeat runs were identical; there is no `sleep`/`random` in tests, Redis points at an unroutable address, and `requests.get` is patched. The graph tests are slow (3-7.5 s each). Tests write run logs into the repo's `logs/`. | `EA/config.py:140` | Point `RUN_LOGS_DIR` at `tmp_path` |
| TST-8 | Low | **Config inconsistencies.** `pytest.ini` uses `--strict-markers` but also ignores `PytestUnknownMarkWarning`, and `--disable-warnings` hides pandas 3 deprecations. Markers are registered twice. `conftest.py` has dead fixtures (`mongodb_test_instance`, `clean_database`). | — | Clean up |

## A7. Environment inventory

**How it runs today.**
- **Locally:** `uv sync`, then `uv run main …`, `uv run sec-scraper-worker`, `uv run earnings-8k-worker`, with `.env` from the current directory.
- **Docker:** `docker compose up` runs a single `worker` service (`workers/run_all.py`), which supervises both consumers as subprocesses. Details:
  - The service bind-mounts `.:/app`.
  - It joins the external network `backend_true_grids_backend_network`.
  - Redis is reached via `host.docker.internal`; Mongo at `mongo:27017`.
  - It mounts `../admin_backend/uploads/ir-filings`.
  - It runs as non-root `gotham` with a Chromium seccomp profile and `shm_size: 1gb`.
- **Python:** 3.12 (`.python-version`, Docker). The system `python3` is 3.9.

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| ENV-1 | High | **Hardcoded developer and sibling paths.** | `docker-compose.yml:50` (`/Users/aijaz/sec_html_filings` default); `env.example:25`; `docker-compose.yml:51` (`../admin_backend/uploads/ir-filings`); `Path.home()/'sec_html_filings'` fallback in 9 places (`sec_scraper_cli.py:132,2126,2304,3833`, `FA/mda.py:148,221`, `FA/tools/html_table_tools.py:43`, `FA/nodes/xbrl_extract.py:83`, `NS/…/restatement_backfill_service.py:151`); `EA/cli/worker.py:101` (`/app/uploads/ir-filings`) | Neutral defaults, named volumes, and one path setting |
| ENV-2 | High | **State on the local filesystem** blocks stateless or scaled deployment: the SEC HTML cache (which the verification gate reads), IR PDF temp files shared with admin_backend through a host folder, `logs/` (12 MB), `.filings_agent/` JSONL (5 MB, unrotated), `.llm_cache/`, `normalization/logs`, the Arelle web cache (unconfigured, in the home directory), `data/reference/sec_company_tickers.json`. | `api/sec_client.py:445-512`; `shared/company_profile.py:1113-1123` (rglob over the whole cache on every call); `NS/core/logging_config.py:73-74` | Object store keyed by accession; logs to stdout; agent state to Mongo |
| ENV-3 | High | **Compose works only on the dev machine.** It depends on another project's stack (external network, `host.docker.internal`), bind-mounts the source tree, and has no healthcheck, no resource limits, and no secrets manager (`env_file: .env` only). Both consumers run in one container, so they can't scale independently. The separate Dockerfile targets exist but aren't used. | `docker-compose.yml:32-60`; `Dockerfile` | Production manifests; one service per consumer; healthchecks |
| ENV-4 | High | **env.example is badly out of date.** **54** variables read by code are missing, including **all API keys** and `SEC_USER_AGENT`. 5 listed variables are read by nothing. `.env` loading depends on the current directory. | §A4 DEAD-13; the tests/env pass lists the names | Generate env.example from the settings module |
| ENV-5 | Medium | **Silent localhost fallbacks** for Mongo and Redis in about 10 modules, while `normalization` fails fast. | `workers/queue_worker.py:57,106,154,377`; `workers/run_all.py:43`; `EA/config.py:47,55`; `FA/config.py:22`; `EA/cli/worker.py:80`; `utilities/helpers/ticker_resolver.py:65` | Require these variables |
| ENV-6 | Medium | **Filesystem side effects at import time:** importing `sec_scraper_cli` creates `./logs` plus a rotating handler, and the worker inherits it. | `sec_scraper_cli.py:27-32`; `utilities/helpers/logger_config.py:60-61` | Configure logging only in `main()` |
| ENV-7 | Medium | **Docker image problems.** Two Chromium installs. `uv:0.7` vs a `uv.lock` at revision 3 *(possibly incompatible; unverified)*. `.dockerignore` leaves out `.filings_agent/`, `.llm_cache/`, `uploads/`, `data/` and `docs/`, so local agent state gets baked into the image. | `Dockerfile`; `.dockerignore` | Fix |
| ENV-8 | Medium | **Chromium needs `shm_size: 1gb`, a custom seccomp profile and user namespaces.** The verifier silently falls back to an **unsandboxed** renderer when running as root or when the sandboxed launch fails. | `shared/sec_html_sign.py:162-185` | Add a `REQUIRE_CHROMIUM_SANDBOX` flag that fails closed in production |
| ENV-9 | Low | **Fixed sleeps** (`sec_scraper_cli.py:965,2735`, `workers/queue_worker.py:459`, `xbrl_parser.py:365,369`); `sys.path` hacks (`sec_scraper_cli.py:15-17`, `worker_10kq.py:10-12`); a root `__init__.py` makes the repo root a package. 42 MB of taxonomy XML is tracked in git. | — | Clean up |
| ENV-10 | — | **No hardcoded secrets** were found in tracked files. `.env` is gitignored and untracked. `logs/` and `.filings_agent/` are ignored. | regex scan | — |

---

# B. Harness design

The repo contains **two independent agent harnesses** and some smaller agents:

- **filings_agent:** a home-grown sequential "ADK-like" runner (`FA/adk/harness.py`) plus a ReAct loop (`FA/agent/loop.py`). Agents: hierarchy, guidance, decide, revenue/cost breakdowns, html_extract, fix_hierarchy, stock_audit.
- **earnings_agents:** a LangGraph DAG (`EA/graph.py`) with two ReAct loops inside nodes (period at `EA/agent/period.py:478`, extraction at `EA/agent/pipeline.py:835`) via `EA/agent/loop.py`, plus one-shot calls: indexer, semantic mapping, identity check.
- **Smaller agents:** `shared/company_profile.py` (uses FA's loop) and `NS/…/restatement_evidence_engine.py` (one-shot LLM per restated value).

## B8. Context management

**How prompts are assembled.**
- Everything is static Python strings; there is no template engine.
- **FA:** `AGENTIC_HIERARCHY_SYSTEM_PROMPT` (15.3 KB, `FA/agent/hierarchy_prompts.py`), `GUIDANCE_SYSTEM_PROMPT` (`FA/agent/prompts.py:18-138`), the decide prompt, and inline task strings (`FA/nodes/hierarchy_agent.py:1323-1356`, `fix_hierarchy.py:120-131`, `revenue_cost_breakdowns.py:~555-600`, `recovery.py:116-123`).
- **EA:** `PIPELINE_SYSTEM_PROMPT` (13.8k chars), `GUIDANCE_CONTRACT_BLOCK` (8.5k), `FINALIZE_DESCRIPTION`, `CF_DEACCUMULATION_BLOCK` (`EA/agent/prompts.py`), `PERIOD_SYSTEM_PROMPT` (`period.py:35`), `INDEXER_SYSTEM_PROMPT` (`indexer.py:38`), plus about 250 lines of inline instructions in `pipeline.py:536-832`. The fixed EA text is about 28k chars per call.

**Conversation history.** History is an in-memory message list per loop. Nothing is persisted, so there is no transcript to replay (B13).

**Memory.**
- **FA:** short-term memory is the message list. Long-term "memory" is the stored Mongo hierarchy, which is fed back as `context_dump`. The ADK memory service is always empty.
- **EA:** `agent_memory_company` in Mongo, written by model tools and injected into later prompts (see EA-6).

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| HAR-1 | High | **No token counting, budgeting, compaction or summarization in either loop.** History only grows. Per-tool character caps exist (FA 8k–60k, `FA/agent/loop.py:33-47`, applied only to `str` results at `:455`; EA 8k/16k/60k, `EA/agent/loop.py:31-34,577-582`), but nothing caps the total: EA at 30 steps can reach about 1.8M chars. `context_dump` is uncapped (`FA/tools/hierarchy_tools.py:1278`). `load_artifacts` returns full `html_text`/`mda_text` uncapped (`FA/adk/builtin_tools.py:163-178`). | as listed | Estimate tokens per provider before each call; replace consumed tool results with summaries; set a hard context budget that fails with an explicit `context_overflow` |
| HAR-2 | High | **The Ollama context window is smaller than the prompts.** `OLLAMA_NUM_CTX` defaults to 4096 tokens, while the FA hierarchy prompt alone is about 4k tokens and EA's fixed text is about 7k tokens. *(Speculative)* Ollama then truncates silently. | `FA/config.py:31`; `EA/config.py:13` | Size `num_ctx` from the prompt, or refuse to start below a minimum |
| HAR-3 | High | **What happens at overflow.** The provider returns a 400, which becomes `AgentProviderError`. FA swallows it, giving a silent "no result" (`FA/nodes/hierarchy_agent.py:1407-1409`, `FA/nodes/guidance.py:153-155`). EA fails the node, and then the worker **retries the same overflow** up to `REDIS_MAX_ATTEMPTS`, because "context length" is not in `_NON_RETRYABLE_MARKERS`. | `EA/cli/worker.py:61-65,659-680` | Make context overflow a typed, non-retryable error |
| HAR-11 | Medium | **Long documents are truncated head-first, with no chunking.** EA's indexer sees only the first 60k chars (`indexer.py:187-193`), and picks the char limit from `LLM_PROVIDER` even when it is routed to `INDEX_LLM_PROVIDER` (`:181-186`). Fetch caps are 3M/4M chars (`EA/config.py:87-88`). The concept list is unbounded (`EA/agent/prompts.py:470-532`). EA copies `raw_text` (up to 3 MB) into every node's state. The good patterns are FA's: MD&A is navigated via tools, and HTML tables are read by row window (`FA/tools/html_table_tools.py:247`). | as listed | Index each exhibit separately; page the concept list through a tool; keep large blobs outside graph state |
| HAR-12 | Medium | **Duplicated and contradictory prompt content.** Cash-flow deaccumulation instructions appear 3 times (`EA/agent/pipeline.py:594-596,654-694,821-832`). "Ignore guidance" is overridden later (`EA/agent/prompts.py:128-132`). The WORKFLOW says to search, while the exhibit message says no search is needed (`prompts.py:224` vs `pipeline.py:742`). The code itself admits the model ignores late blocks (`pipeline.py:655`). Dead overlapping prompts in FA (`FA/agent/prompts.py:187-393`). | as listed | Build prompts from composable sections with one owner per rule; snapshot-test the final rendered prompts |
| HAR-13 | Medium | **Prompt caching is not used, and the layout defeats prefix caching.** EA puts per-company `{concept_list}` in the middle of the fixed template (`EA/agent/prompts.py:222`), with large fixed blocks after the per-company text (`pipeline.py:512-596`). FA's decide and guidance agents append per-filing data to the *system* prompt (`FA/nodes/decide.py:59-63`, `FA/nodes/guidance.py:122-130`). FA's hierarchy agent does this correctly (static system prompt first). | as listed | Put all fixed text first and variable text last, in the user turn. Use explicit cache control where the provider supports it (DeepSeek caches prefixes automatically; Anthropic and Gemini need explicit markers). |
| HAR-14 | Low | **The dev LLM cache key ignores the bound tools and the model override.** | `FA/llm.py:186-194`; `EA/llm.py:322,347,378,398` | Hash the tools and the model into the key |

## B9. Agent loop

| Aspect | filings_agent | earnings_agents |
|---|---|---|
| Control flow | Sequential runner over a DAG (`FA/graph.py:218-230`). Guidance runs in a background thread. Hierarchy fans out up to 3 bundles in parallel. | Linear LangGraph with short-circuit on failed/skipped (`EA/graph.py:45-53,145-185`). Explicitly "no verifier agent and no retry loop" (`pipeline.py:1426`). |
| Stop conditions | A finalize tool that passes `finalize_validator`; 3 consecutive non-resolving turns; repeated identical calls; step cap | A finalize tool call; a provider error; step cap |
| Max steps | `AGENT_MAX_STEPS=8`, hard-capped at 10 (`FA/config.py:90`). Call sites pass 6–14. The docstring still says "open-ended". | `EARNINGS_AGENT_MAX_STEPS=30` per loop (`EA/config.py:105-108`). `max_steps or …` turns `0` into 30 (`loop.py:462`). |
| Retry | LangChain `max_retries` (1–3). `with_recovery` retries nodes immediately with no backoff. | No loop retry. LangChain's default `max_retries=2` × a 120 s timeout means a 6-minute stall per step (`EA/llm.py:284-289`). |
| Timeouts | Per-request only (DeepSeek 240 s). Ollama ignores the timeout. | Per-request only. **`ChatOllama` has no timeout** (`EA/llm.py:471-476`). |
| Cost limits | **None** | **None** |
| Cancellation | Only via `fut.cancel()` on the guidance future, which can't stop a running thread | SIGTERM → job released back to the queue (`EA/cli/worker.py:546-549,621-630`). In-flight LLM calls are not cancellable. |

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| HAR-4 | High | **The verifier can be bypassed.** A plain-text reply containing `{` or the word "finalize" ends the loop. FA then accepts any regex-matched JSON **without** running `finalize_validator`. Decide and guidance consume that output unvalidated. EA's recovery regex can't match the required `__evidence__` dict, so near-final answers are discarded. | `FA/agent/loop.py:305-308,482-492`; `EA/agent/loop.py:434,500-503` | Treat a missing finalize call as a non-resolving turn; run the validator on recovered JSON |
| HAR-6 | High | **No cost limits and no per-job wall-clock deadline.** A hung call holds a job forever, and the heartbeat keeps it marked alive, so the job is never recovered. Worst case per filing in FA is about 30+ LLM calls (10 steps × 3 bundles + breakdowns + guidance + decide). | `EA/cli/worker.py:335`; `db/redis/queue.py` heartbeat | Per-job token/dollar budget and deadline, passed into every call |
| HAR-7 | Medium | **Error classification by substring.** `shared/hooks.py:143` formats errors as `"{node} raised: {exc}"` with no type, so `_PERMANENT_PATTERNS` (`"typeerror:"`…) never match. The `"429"`/`"402"`/`"50x"` substrings can match accession numbers. `_raised_exception` stays set and causes later semantic failures to be retried. | `FA/recovery.py:40-69,171,206`; `EA/cli/worker.py:61-65,660-663` | Classify on exception types |
| HAR-8 | Medium | **Non-idempotent nodes are retried.** `with_recovery` wraps `persist`, which can run destructive `pre_write_hook` and promotion deletes before raising *(speculative re: where exceptions occur)*. | `FA/graph.py:193-201`; `FA/nodes/persist.py:147-200` | Don't retry persist; make writes idempotent |
| HAR-9 | Medium | **Orphan guidance thread.** `fut.result()` has no timeout, and the thread is cancelled only on one route. On an early exit, the background guidance agent keeps calling the LLM and its results are discarded. | `FA/graph.py:75-119` | Cancel on every END route; add a stop event; use a timeout |
| HAR-10 | Medium | **Failures are swallowed.** FA catches everything around the hierarchy agent, despite "must remain visible" (`FA/agent/loop.py:50-51` vs `hierarchy_agent.py:1407-1409,1762-1787`). The FA audit log shows **207 `no_result` vs 363 `finalize`**, so about 36% of agent loops produce nothing, and 4 runs hit HTTP 402 "Insufficient Balance". EA identity gates fail **open**: the LLM check returns a match on any exception (`EA/agent/pipeline.py:178-180,1350-1372`). | as listed | Surface failures as metrics; make identity gates fail closed |
| HAR-15 | Low | **Fragile structured output.** `finalize_*(result_json: str)` makes the model double-escape the whole result as a JSON string. Hierarchy tools take JSON-in-a-string arguments, which bypasses schema validation. There is no `max_tokens` anywhere. | `EA/agent/loop.py:439-445`; `FA/tools/hierarchy_tools.py:547,844,991,1043` | Typed pydantic tool args; provider JSON-schema mode; set `max_tokens` |

## B10. Tools

- **Registry.** Neither harness has one.
  - **FA:** each node builds its toolset in a closure (`build_unified_hierarchy_tools`, `build_html_table_tools`, `build_mda_tools`, `build_review_tools`), plus ad-hoc `StructuredTool`s.
  - **EA:** 17 tools are closures in `build_pi_tools` (`EA/agent/tools.py:34-947`); memory tools are added separately (`pipeline.py:615`).
  - Tool lookup is a linear name match in both, so duplicate names would shadow each other silently.
- **Schemas.** LangChain `@tool` infers schemas from type hints. Many FA tools take JSON strings, which loses that validation.
- **Validation and sandboxing.** Arithmetic tools use safe AST whitelists (`EA/agent/tools.py:527-583`, `FA/tools/review_tools.py:34-55`). EA `search` is substring-based, so it can't hit ReDoS. **Exception:** `shared/company_profile.py:526-533` compiles a **model-supplied regex** and runs it over a whole filing (ReDoS). FA file access is limited to HTML paths built from accession and ticker, not from model input.
- **Result limits.** Per-tool character caps with a hard cut and no pagination hint, except `read_html_table`, which has `start_row`/`max_rows`.

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| FA-1 | **Critical** | **`fix_hierarchy` applies LLM `merges` by deleting `concept_values` and concept rows, then overwrites path, parent and order for every proposed row.** There is no finalize validator, no check that every stored concept was placed, no dry-run, no backup or transaction, and no gate. It is triggered by `--fix-hierarchy`. | `FA/nodes/fix_hierarchy.py:150-222`; `sec_scraper_cli.py:4177` | Dry-run diff by default, `--apply` to write, transaction or backup, and a validator that requires every concept to be placed |
| FA-2 | High | **The hierarchy stage runs a destructive `delete_many` before the decide/persist gate, and errors are swallowed** (`except Exception: pass`). LLM `decide_mapping` output also becomes `concept_promotions` that persist deletes (gated by decide, but with no human approval). | `FA/nodes/hierarchy_agent.py:1123-1161` **[verified]**; `FA/nodes/persist.py:166-200` | Move it into persist, behind the decision gate; log instead of `pass` |
| EA-6 | High | **Model-written long-term memory.** The `remember_alias`/`layout`/`currency`/`period` tools write to Mongo `agent_memory_company` mid-run, before any save gate, and even if the run later fails. That memory is injected into later prompts, **including the period agent's**, which decides which collection values go into. The read-modify-write loses updates under concurrency. `learnings[:30]` keeps the *oldest* entries, so new learnings are silently dropped while the tool still reports "Remembered". | `EA/agent/memory.py:118,179-217`; `EA/agent/pipeline.py:500-522`; `EA/agent/period.py:443-445` | Commit memory only after a successful save; record provenance and expiry; use `$push`/`$slice`; keep memory out of the period prompt |
| EA-1 | **Critical** | **Replace and upsert are not wired up.** `EA/cli/earnings.py:481-485` and `EA/cli/worker.py:266-270` set `state["replace"]`/`["reload"]`. Neither key is in `EarningsAgentState`, so LangGraph drops them. The nodes read only `force_replace` (`EA/nodes/check.py:96,107`, `EA/nodes/save.py:155`), which only `EA/backfill.py:202` sets **[verified]**. The run report still records `mode="replace"`. | as listed | Map to `force_replace` **only after EA-2 is fixed**; add a regression test |
| EA-2 | High | **The hard-replace path deletes, then writes.** Its delete filter lacks `earning_data: True`, so it **deletes official 10-K/10-Q/20-F rows**. `check_period` also skips the official-data guard under `force_replace`. A failed `bulk_write` leaves the period empty. This contradicts AGENTS.md ("replace … only after every incoming value passes verification"). The default path also stale-sweeps. | `EA/integrations/normalize.py:1054-1092` **[verified]**; `EA/nodes/check.py:96` | Scope the filter to earnings rows; write first, then sweep, using a save token; use a transaction |

## B11. Model/provider layer

**There is no provider-agnostic interface.** Each pipeline has its own factory (`FA/llm.py`, `EA/llm.py`; see DUP-1). Each factory has two kinds of builder:
- `build_llm()`: text `invoke(str)->str` adapters for Groq, DeepSeek, Gemini and Ollama
- `build_chat_llm()`: raw LangChain chat models for tool calling

Gemini goes through the native `google-genai` SDK. Nothing calls `google-adk` or `litellm`.

### Model call sites

- **FA:**
  - `FA/agent/loop.py:284` is the only production call. It is reached from hierarchy, fix_hierarchy, breakdowns, html_extract, guidance, decide, stock_audit and `shared/company_profile.py:727,797,853`.
  - `FA/recovery.py:125` (recovery judge) is never active.
- **EA:**
  - `EA/agent/loop.py:475`: period and extraction loops
  - `EA/agent/indexer.py:213`
  - `EA/agent/derive.py:851`: semantic mapping
  - `EA/agent/pipeline.py:162`: identity check
  - `EA/graph.py:72`: guidance, which goes through FA's stack
- **Normalization:** `NS/…/restatement_evidence_engine.py:677`, via FA's `build_llm`.

### Model ids

All come from env.
- **FA:** requires `MODEL_NAME`, with `HIERARCHY_MODEL`/`GUIDANCE_MODEL` per role (ignored for Ollama).
- **EA:** hardcoded defaults `deepseek-chat`, `openai/gpt-oss-120b`, `llama3.1:8b`, `gemini-2.5-flash` (`EA/config.py:12-45`). `MODEL_NAME` is applied as a fallback to every provider, so the indexer could ask Gemini for `deepseek-chat` *(speculative)*.
- The default provider is `deepseek`, and production traffic is DeepSeek (per the audit log).

### Model-specific differences

- **Tool-call formats:** delegated to LangChain's `AIMessage.tool_calls`. EA pads missing ToolMessages for an OpenAI/DeepSeek 400 error (`EA/agent/loop.py:336-383`).
- **Structured output:** JSON mode or brace-slicing. Strict schema is used only for Ollama.
- **Streaming:** none.
- **`max_tokens`:** none.
- **Usage metadata:** ignored.

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| HAR-5 | High | **Two drifting provider layers plus three SDK paths.** | DUP-1, DEP-2 | One `shared/llm` interface: `chat(messages, tools, schema, budget) -> (msg, usage)`, with adapters per provider and a normalized usage record |
| EA-3 | High | **The EA Groq limiter can deadlock.** The `while True` loop never exits when a single request's estimated tokens exceed `GROQ_TPM` (default 12000; the indexer prompt is about 15.8k). FA already fixed this. | `EA/llm.py:82-112`; `EA/config.py:25` | Port FA's fix (or consolidate) |
| EA-4 | Medium | **`LLM_CACHE=1` breaks every EA agent run.** `_CachedLLM` has no `bind_tools`, so it raises `AttributeError`, which isn't caught. | `EA/llm.py:456-457,477-478`; `EA/agent/loop.py:450-454` | Implement `bind_tools` on the wrapper |
| HAR-16 | Medium | **Gemini silently disables every agent.** `build_chat_llm` raises for Gemini, and the loop turns that into `None`, giving "no result" everywhere. In FA this also blocks persisting new concepts. | `FA/llm.py:555-561`; `FA/agent/loop.py:247-252`; `EA/llm.py:460-466` | Validate provider capabilities at startup and fail loudly |
| HAR-17 | Low | **DeepSeek "thinking" mode with tool calls may need `reasoning_content` passed back**, and `ChatOpenAI` drops it *(speculative)*. | `FA/llm.py:311-318` | Test it, or disable thinking for tool loops |

## B12. Multi-agent coordination

- **Spawning.** No agent spawns other agents. Concurrency comes from three sources:
  - threads inside a filing (FA guidance thread; hierarchy fan-out of up to 3 bundles, `FA/nodes/hierarchy_agent.py:1715-1718`)
  - the CLI `ThreadPoolExecutor` (`EA/cli/earnings.py:945,982`)
  - several worker processes or containers on `ReliableQueue` (BLMOVE + heartbeat, `db/redis/queue.py:88-105`)
- **Shared state.** Each pipeline passes a state dict (FA passes it by value per step, `FA/adk/harness.py:228`). Bundles are mutated in place, and hooks are thread-local.

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| FA-3 | High | **Unbounded memory growth in the long-running XBRL worker.** `ADKGraphRunner.invoke` creates a session per call that is never removed. Each step stores the full state as an event, and artifacts store `html_text`/`mda_text` per session. The runner is cached on the app, and the app is built once per worker. | `FA/adk/harness.py:110-128,240-248,448-463` **[verified]**; `sec_scraper_cli.py:595-609`; `workers/queue_worker.py:434` | Drop the session after `invoke`; don't stage raw HTML |
| CONC-1 | High | **Cross-process read-modify-write races on company data.** FA's hierarchy agent reads stored rows, reasons for minutes, then persist writes paths and order keys and promotes or deletes concepts, with no lock or version check. EA's stale sweep of a second job can delete the first job's rows, and `check_period` → save is check-then-act. EA's memory update is read-modify-write. Q4 derivation reads Q1–Q3 while other workers may be writing them. *(Partly speculative; depends on unique indexes.)* | `FA/nodes/hierarchy_agent.py:779`; `EA/integrations/normalize.py:1078-1092`; `EA/nodes/check.py:93-96`; `EA/agent/memory.py:186-203`; `EA/integrations/q4.py:432` | Per-CIK (or per-CIK+period) Redis lock or Mongo lease; optimistic version field |
| CONC-2 | Medium | **Thread-local hooks are lost in worker threads.** The hierarchy and guidance threads don't inherit `report_call`/node callbacks, so their events never reach `audit.jsonl` (1,164 `call` events vs 7,951 `tool_call`). `_NetworkDiagnosticHandler` is attached to global loggers in every loop, so concurrent loops cross-report. | `shared/hooks.py:25,82-88`; `FA/agent/loop.py:267-274` | Use `contextvars.copy_context().run` when submitting work |
| CONC-3 | Medium | **The JSONL ledgers are not process-safe** (in-process `threading.Lock` only). The resume index is cached per process and keyed by accession only, with no code or prompt version. | `FA/audit.py:30,43`; `FA/session.py:44,101-119` | Move to Mongo, or use one file per process; add a version to the resume key |
| CONC-4 | Low | **Lazy Mongo singletons have no lock.** Re-queued jobs go to the back of the queue with no growing backoff. | `EA/integrations/normalize.py:30-35`; `EA/integrations/q4.py:58-62`; `EA/cli/worker.py:679` | — |

## B13. Observability

**What exists:**
- structured node start/end/error logs (`shared/hooks.py:91-153`)
- `report_call` progress to Redis pub/sub and per-run log files (`EA/progress.py`, `EA/filelog.py`, `shared/run_logger.py`)
- FA's `.filings_agent/audit.jsonl`: 4.65 MB, 19k lines, event types tool_call, node, llm_step, call, finalize, write_decision, no_result, provider_error
- `session.jsonl`, the resume ledger
- `gotham_run_reports`, written on success only (`EA/cli/worker.py:418-436`)

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| OBS-1 | High | **No token, cost, latency or model-id tracking** on any agent path. `usage_metadata` is ignored. FA's `llm_step` logs only the step number and provider (`FA/agent/loop.py:280`). EA counts LLM calls by matching the text "→ calling llm" (`EA/progress.py:225-244`). | as listed | Record one usage line per call (run_id, agent, model, input/output/cached tokens, latency, cost) to Mongo |
| OBS-2 | Medium | **No session replay.** Prompts, responses and tool results are never stored. FA's audit log has full tool *args* (up to 12 KB per line) but no responses, and finalize logs only key names. There is no correlation id: `run_id` appears only in `session.jsonl`. | `FA/agent/loop.py:361,405-411` | Store a transcript per run (prompt hash, messages, tool I/O, model, usage). This also feeds the evals (B15). |
| OBS-3 | Medium | **Failed and skipped runs are invisible.** EA writes no run record for them; the `earnings-failures` CLI reads a dead collection (DEAD-11). Nothing tracks FA's 36% `no_result` rate. The gate's `withheld` ratio is not a metric. | — | A run record for every terminal state; metrics plus alerting |
| OBS-4 | Low | **Logs are unrotated or noisy.** `audit.jsonl` is append-forever. `curl --verbose` output is logged at INFO. Normalization status loggers use `propagate=False`, so they never reach the run log file. | `FA/audit.py:43`; `EA/integrations/playwright.py:155-178`; `NS/core/logging_config.py:231,283` | — |
| OBS-5 | Low | **No tracing** (OpenTelemetry/LangSmith). Configuration for this is unused (`AGENT_AUDIT_DIR`). | `FA/config.py:157` | Add tracing after OBS-1 |

## B14. Safety and security

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| SEC-1 | High | **Prompt-injection exposure.** Filer-controlled text (XBRL labels, HTML table cells, MD&A, 8-K/6-K exhibits, PDFs, arbitrary `--url` content, admin-uploaded PDFs) goes into prompts and tool results **undelimited, with no data-not-instructions framing**. FA's decide agent puts validation findings in its *system* prompt. EA cited `__evidence__` lines are stored but never checked against the source. The restatement engine's `evidence_text` is not checked to be a substring of the excerpts. **Limits on the damage:** XBRL values must pass the SEC gate, and FA's decide step can only narrow a write. **No such limits:** EA earnings values, EA memory (EA-6), hierarchy merges (FA-1/2), company profiles, restatement evidence. | `EA/agent/pipeline.py:699-704,736-740,1275-1313`; `FA/nodes/decide.py:28-63`; `FA/nodes/hierarchy_agent.py:1316-1356`; `NS/…/restatement_evidence_engine.py:705,724` | Delimit and label untrusted content; check each value and quote against the source deterministically; run identity checks outside the agent |
| SEC-2 | High | **SSRF.** `payload["filing_url"]` from Redis and the CLI `--url` are fetched with `requests` (following redirects), `curl --location` (no `--proto =https`, no `--` before the URL) and headless Chromium. There is no scheme or host allowlist and no block on private or link-local addresses. `"sec.gov" in u` is a substring test. There is no download size limit or PDF page or time limit. | `EA/cli/worker.py:223`; `EA/integrations/http.py:76,87-92`; `EA/integrations/playwright.py:58-96,154-170`; `EA/nodes/fetch.py:140-197,309,353-355` | Allowlist schemes and hosts; resolve the host and reject private IPs; cap size and pages; parse the URL instead of substring matching |
| SEC-3 | High | **Path traversal plus file deletion.** `temporary_filing_id` from the queue payload is joined to the temp directory, then read and **`unlink`ed**. An absolute path or `../` lets a queue producer delete any file the worker can write. | `EA/cli/worker.py:95-107,162-166`; `EA/nodes/fetch.py:296-303` | Require a UUID pattern; `resolve()` and check the result stays inside the temp directory |
| SH-1 | High | **The gate has a weaker HTML-recovered path.** Items with no `fact_id` whose *self-declared* `source` is in `_HTML_RECOVERED_SOURCES` are checked by `verify_rendered_table_cell`, which uses fuzzy label matching (token subset plus 2 extra tokens), a blind `(1, 1000, 1e6)` scale fallback, ±0.005×scale tolerance, and checks the period only when headers contain a year. It returns the first match with no uniqueness check, and for cost concepts the sign comes from the input value. Added in `8ab4c9f` (2026-12-04). This is arguably a weakening of the mandatory gate. | `shared/sec_html_sign.py:60-64,1063-1227,1327-1348` | Require a unique cell, a column↔period mapping, the sign from the cell, and consumed-cell tracking; don't trust `source`. Record the policy in `decisions.md`. |
| SH-2 | Medium | **Silent fallback to an unsandboxed Chromium** in unscripted mode (when running as root or when the sandboxed launch fails), rendering untrusted HTML. Docker mitigates this, but the code doesn't enforce it. Scripted mode is well hardened: mandatory sandbox, request interception restricted to sec.gov GETs, CSP, WebSockets blocked. | `shared/sec_html_sign.py:162-185,614-742` | `REQUIRE_CHROMIUM_SANDBOX`, with startup abort |
| SH-3 | High | **The gate is a single point of failure.** If Chromium or the cached HTML is missing, every XBRL write is withheld: persist catches the error per statement, and the pipeline "runs" while writing nothing. The startup probe only logs. | `NS/…/normalization_service.py:668-671`; `FA/nodes/persist.py:251-256`; `sec_scraper_cli.py:3781`; `workers/queue_worker.py:427` | Fail-fast health check; alert on the withheld ratio |
| SEC-4 | Medium | **Model-supplied regex in `company_profile` `grep`** (ReDoS). | `shared/company_profile.py:526-533` | Literal search, or the `regex` module with a timeout |
| SEC-5 | Medium | **Secrets and data handling.** Keys come only from `.env` via `load_dotenv()` at import, and are not logged (an audit-log grep for key patterns found 0 hits). Provider error bodies are logged and published to Redis. `.llm_cache/` stores full prompts with filing content. Filing data goes to DeepSeek by default; it is public data, but there is no written egress policy. | `EA/config.py:5-7`; `FA/config.py:15-17`; `EA/agent/loop.py:481-486`; `EA/llm.py:125-154` | Secret manager in deployment; document the data-egress policy |
| SEC-6 | High | **No human approval points.** FA's `review/` package is empty: the corrections code was deleted in `5ea22e2`. `AGENT_MODE="strict"` ("corrections require explicit approval") is never read. Nothing asks for approval before `--replace`, `--fix-hierarchy`, concept promotions or memory writes. | `FA/review/__init__.py`; `FA/config.py:108-112` | Explicit `--apply`/approval for destructive operations; delete the dead flag |
| FA-5 | High | **Phantom kill switches.** These variables are defined or documented but have no effect: `HIERARCHY_AGENT_ENABLED` (env.example and the test guard **[verified]**), `HIERARCHY_AGENT_FAILURE_POLICY`, `CONCEPT_AGENT_*`, `AGENT_MODE`, `AGENT_REVIEW_ENABLED`, `MEMORY_ENABLED` (FA), `NODE_MAX_RETRIES`, `AGENT_SESSION_ENABLED`, `AGENT_BATCH_RESUME`, `AGENT_AUDIT_DIR`. Operators believe they have controls they don't. | `env.example:31,51,58`; `FA/config.py:72-77,108-167`; `tests/conftest.py:20` | Wire each one up or delete it |

## B15. Evaluation

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| EVAL-1 | High | **There are no evals and no regression datasets for agent behavior.** Tests are unit tests with scripted or mocked models: FA `tests/unit/agent` (26 files) covers loop mechanics, decision, persist gate and validators; EA `tests/unit/earnings` (36 files, mostly ported) covers step cap, tools, scale, guards. A grep for eval/golden/cassette finds nothing. `tests/fixtures/filing_agent_*.json` are pipeline fixtures, not labelled expectations. There are no prompt snapshot tests. Prompt edits, the most frequent kind of change, have no safety net. The only quality signal is the untracked 36% FA `no_result` rate. | `tests/`; `tests/fixtures/` | Build a golden set: about 30 earnings documents (8-K HTML, 6-K, IR PDF, YTD cash flow, multi-exhibit, foreign currency) with expected `concept_metrics`/period, and about 20 XBRL filings with expected hierarchy trees. Replay recorded LLM responses in CI and score live runs nightly. Track the finalize rate, validator rejections and steps per filing. |
| EVAL-2 | Medium | **Tests keep dead code looking alive.** Tests for the dead ADK pieces make that code look used. | `tests/unit/agent/test_adk_and_stock_audit.py` | Delete them together with the code |

## Tooling

| ID | Sev | Issue | Evidence | Fix |
|---|---|---|---|---|
| TOOL-1 | High | **No CI, pre-commit, Makefile, linter config or coverage floor.** `pyrightconfig.json` exists, but pyright is not a dependency. This is why TST-1 and TOOL-2 went unnoticed. | — | The phase planned in AGENTS.md |
| TOOL-2 | High | **ruff (default rules, `--isolated`) reports 365 findings, including 12 F821 undefined names, 1 F823 and 1 F601 — likely real runtime bugs.** Examples: `sec_scraper_cli.py:2668-2678`; `core/processors/statement_processor.py:1500-1501`; `EA/integrations/edgar.py:535`; `EA/cli/earnings.py:920` (`OPENAI_MODEL`); `NS/database/tracker.py:105`; `NS/…/normalization_service.py:2974` (F823); `EA/integrations/q4.py:413` (duplicate dict key). Also 183 unused imports and 10 bare excepts. | ruff output | Fix the F8xx findings now; add ruff to CI |
| TOOL-3 | Medium | **pyright reports 581 errors** (364 in tests; 50 in FA, 35 in NS, 33 in core, 33 in EA, 22 in shared, 19 in `sec_scraper_cli`). Top rules: reportArgumentType 227, reportOptionalSubscript 122. | pyright output | Adopt a baseline and only allow the count to fall |
| TOOL-4 | Medium | **Error handling (core scope).** 254 handlers: 167 broad, 9 bare, 30 `pass`/`continue`, 25 debug-only. `safe_processing_operation` turns `TypeError`/`KeyError` into "filing failed". Several functions convert crashes to `None`/`False`, so the worker can't route real crashes to the dead-letter queue. | `utilities/helpers/error_handling.py:20-57`; `core/processors/statement_processor.py:53-61`; `api/sec_client.py:125-130,514-521`; `database/config/mongodb_config.py:33-35` | Catch narrow exceptions; let the worker classify errors |
| TOOL-5 | Medium | **Normalization bugs found while auditing.** Only `'10-Q'` routes to the quarterly repos, so `10-Q/A` goes to the annual collections *(end-to-end impact unconfirmed)*. Primary-document selection excludes every file starting with "r". A failed fetch is cached as `None` for the life of the process. Comparative and restatement slice failures are logged at DEBUG only, so data is lost silently. | `NS/…/normalization_service.py:113-133,553`; `NS/…/restatement_evidence_engine.py:229,250-255` | Fix each with a regression test |
| CORE-1 | High | **Hardcoded DB name.** `sec_scraper_cli.py:152` binds the dedup and `--replace` collections to `client['normalize_data']`, while writes go to `DATABASE_NAME` **[verified]**. With a staging DB name on a shared URI, `--replace` deletes production rows (`:1499-1500`) and dedup reads the wrong DB. | as listed | Use `_database_name`; add a regression test |
| NS-1 | High | **Deaccumulation is always rejected, but reported as success.** `_save_period_data` calls `reject_unverified_value` unconditionally, so the following 270 lines are dead **[verified]**. The error is caught and logged (`quarterly_service.py:311-317`), and the CLI prints "✓ cashflow … deaccumulated" (`sec_scraper_cli.py:323-332`) **[verified]**. The same pattern exists at `normalization_service.py:2920-2925` and `q4_calculator.py:299`. The rejection itself matches AGENTS.md; the dead code, stale tests and false messages don't. | as listed | Remove the dead paths; report "withheld (unverified)"; fix the tests; record the policy in `decisions.md` |

---

# C. Priorities and risk

## Riskiest areas to change, from most to least risky

| Rank | Area | Why it is risky | Safety net needed before refactoring |
|---|---|---|---|
| 1 | **`shared/sec_html_sign.py`** (the gate) | Every XBRL value passes through it. Loosening it admits bad data silently; tightening it withholds data silently (warnings only). It grew 2.5× in 2 days. A 350-line JS string must stay consistent with the BeautifulSoup checks. The browser pool is shared with agent tools. | Withheld-ratio metric; negative tests for ambiguity, scale and period; Chromium tests marked |
| 2 | **`core/extractors/xbrl_parser.py` period and fact selection** (`_extract_primary_period_from_contexts`, `_select_best_primary_fact`, `_filter_facts_to_primary_period`, `_build_hierarchy_tree`) | Encodes per-company fixes (52/53-week years, DELL, KR). Huge functions with bare excepts. 22% coverage in core. Changes silently alter which values get stored. | Golden-filing snapshot tests of the extracted output |
| 3 | **`normalization_service.persist_statement_bundle` / `_create_value_record` / `_create_dimensional_value_record`** and **`EA/integrations/normalize.upsert_concept_values`** | Write order, dedup identity (`core/row_identity.py`), merge and stale-sweep deletes, hidden HTTP and LLM calls. Both pipelines write the same `normalize_data` collections. Tests are already partly red. | Green tests; a delete inventory; per-CIK locking |
| 4 | **`EA/agent/loop._parse_llm_response`** (scale and sign heuristics) and **`EA/agent/pipeline._run_extraction_pass`** (1,123 lines) | They decide thousands vs millions and signs. Prompt block position measurably changes model behavior. There are no evals. | EVAL-1 golden set; prompt snapshot tests |
| 5 | **`FA/nodes/hierarchy_agent.py` + `FA/tools/hierarchy_tools.py`** (about 3,100 lines) | Fractional order keys and path identity for stored hierarchies, hidden in a 1,040-line closure; 13 and 11 fix commits respectively. | Golden hierarchy trees; unit-testable tool functions |
| 6 | **`sec_scraper_cli.SECDataScraperApp`** | Owns upsert/replace semantics, `delete_many`, deaccumulation and Q4 triggering. Tests patch private attributes. Workers import it. | Extract the service behind the current interface first |
| 7 | **`EA/agent/period.py`** | It alone decides quarterly vs annual and the fiscal year, so it chooses which collection values go into. It is affected by injected memory. | Eval cases for period detection |
| 8 | **`FA/llm.py` / `EA/llm.py` / config consolidation** | Changing defaults changes which model and retry policy production uses. `shared/` already depends on FA's config. | Pin the current resolved config per role in a test |
| 9 | **Workers and queue** (`workers/queue_worker.py`, `db/redis/queue.py`, `EA/cli/worker.py`) | Job-loss fixes only landed on 2026-12-05. The Redis keys and the `sec:worker:events` channel are an external contract with admin_backend. 8% coverage. | Queue contract tests |
| 10 | **`utilities/helpers/period_utils.py`** | 17 importers across every package; fiscal math errors spread everywhere. | Property tests over fiscal-year-end variants |

**Low-risk, high-value cleanup** (deletions behind unchanged interfaces):
- DEAD-1..14
- the xbrl_parser export code
- the statement_processor URL chain
- the shims
- unused dependencies
- the normalization CLI and taxonomy
- the fake-ADK decorations
- the packaging lists

## Suggested order of work

Each phase should end with green tests and a `progress.md` entry.

0. **Stop the bleeding, with no behavior change:**
   - Isolate the real-Mongo test (TST-2).
   - Add the no-LLM test fixture (TST-4).
   - Get `uv run pytest` green (TST-1): align the tests with the gate policy and write the decision down.
   - Fix the F821/F823 bugs (TOOL-2).
   - Add a Makefile, CI, ruff, a pyright baseline and a coverage floor (TOOL-1).
   - Correct the offline command in AGENTS.md (TST-3).
1. **Security and data-loss fixes:**
   - SEC-2 (SSRF), SEC-3 (path traversal), CORE-1 (hardcoded DB)
   - EA-3 (Groq deadlock), EA-4 (`LLM_CACHE` breaks agents)
   - FA-1 (dry-run + `--apply` for fix_hierarchy), FA-2
   - EA-2 then EA-1, in that order: fix the delete filter and atomicity **before** wiring up `force_replace`
   - FA-3 (memory leak), SH-2 (require the sandbox), HAR-3 (overflow is non-retryable)
2. **Visibility and measurement:**
   - OBS-1 (usage, cost and model per call), OBS-2 (transcripts), OBS-3 (run records for every terminal state)
   - EVAL-1 (golden sets plus replay)
   - Phantom flags: wire up or delete (FA-5)
3. **Harness hardening:**
   - HAR-1/2 (token budget, compaction, Ollama context)
   - HAR-4 (close the verifier bypass), HAR-6 (cost and deadline limits)
   - HAR-7/8 (typed errors; no retry of persist)
   - EA-6 (gate memory writes), SEC-1 (untrusted-content framing plus deterministic evidence checks), SH-1 (tighten or retire the HTML-recovered path)
   - CONC-1 (per-CIK locks)
4. **Consolidation:**
   - One `shared/llm`, one loop, one config/settings module, one SEC HTTP client (UA, limiter, retry), one Mongo/Redis factory, one logging bootstrap
   - Resolve ARCH-1..4 (package boundaries; decide whether normalization really is separate)
   - NAM-1 (one DB layer)
   - Prompt restructuring for caching (HAR-12/13)
5. **Decomposition:** split the god files along the seams in §A5, guarded by the eval and snapshot suites from phase 2. Archive `../earning_agent` (DUP-20).
6. **Cloud readiness:** ENV-1..8 (object storage for HTML, PDFs and agent state; logs to stdout; production manifests; one service per consumer; healthchecks; secrets manager; env.example generated from settings).

## Decisions this audit needs from the owner

Record each in `decisions.md`.

1. **Should `normalization/` stay a separate package?** If yes, invert its dependencies. If no, fold it in. (ARCH-1)
2. **Which DB layer is canonical?** The recommendation is `db/`. (NAM-1)
3. **What is the policy for derived values** (deaccumulated cash flow, Q4) under the gate? Keep rejecting, or design verified derivation? (NS-1)
4. **What is the policy for HTML-recovered values,** and should the "displayed sign" policy (iXBRL `sign=` is ignored) stand? (SH-1)
5. **Which deletes are allowed in the default (non-replace) paths?** (ARCH-9, EA-2)
6. **Which agent framework to standardize on:** LangGraph, the home-grown runner, or a plain loop. Then drop `google-adk`/`litellm` if they are unused. (NAM-3, DEP-2)
