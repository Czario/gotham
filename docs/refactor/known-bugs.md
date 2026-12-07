# Known bugs

Bugs found but not yet fixed: symptom, how to reproduce, suspected location, status.

Every entry has a test that pins the CURRENT behavior (a characterization test
that passes today) or a quarantine line in `tests/quarantine.txt` (strict
xfail). When you fix a bug, flip its test to assert the correct behavior, in
the same commit, and move the entry to "Fixed" with the commit id.

Severity: **H** = data loss/corruption, security, or a production crash path ·
**M** = wrong result or a silently ignored setting · **L** = misleading or
latent.

## Test-suite defects (quarantined)

| ID | Sev | Symptom | Repro / where | Status |
|---|---|---|---|---|
| KB-1 | H | 10 graph tests run the real LLM (no `chat_llm` injected; `build_chat_llm` read the developer `.env`). With keys present they called DeepSeek: cost, network, nondeterminism (audit TST-4). | `tests/quarantine.txt` (KB-1): `tests/unit/agent/test_decision.py` ×4, `test_guidance.py` ×1, `test_hierarchy_agent_unified.py` ×1, `test_persist_gate.py` ×4. The hermetic plugin now blocks the real calls, so they fail deterministically. | Fixed (D-126): the tests use the offline router model (`tests/support/router_model.py`); unquarantined. |
| KB-2 | M | 8 normalization tests are stale: the sign-verification gate now rejects deaccumulated values (6), or the fixture has no SEC HTML (2). | `tests/quarantine.txt` (KB-2) | **Fixed (D6, D-134).** The 6 deaccumulation tests give their inputs gate evidence and pass; the 2 plumbing tests pass a stand-in verifier (`tests/support/fake_verifier.py`). Quarantine is empty. |
| KB-3 | L | 5 tests are stale after deliberate behavior changes: amendment forms included (2), DeepSeek timeout default now 240, not 120 (1), fixture lacks `filing_date` (1), write path changed (1). | was `tests/quarantine.txt` (KB-3) | Fixed (D-126): tests updated to the current behavior; unquarantined. |

## Product bugs (pinned by passing characterization tests)

| ID | Sev | Symptom | Location | Repro test |
|---|---|---|---|---|
| KB-4 | H | Earnings `mode: replace` / `upsert` from the worker are not in `EarningsAgentState`; the save node reads `force_replace`, so a replace job is written as a normal upsert. | `earnings_agents/state.py`, `earnings_agents/nodes/save.py:155` | `tests/characterization/test_known_bug_behavior.py::test_kb4_*` **Kept as documented behavior (owner D5, D-128/D-136): not fixed; the characterization test pins it.** |
| KB-5 | H | `hard_replace=True` deletes **all** rows for the period, including official 10-Q/10-K values, not only earnings (8-K) rows. The default upsert also sweeps every earnings row that this run did not write. | `earnings_agents/integrations/normalize.py:814` `upsert_concept_values` | `tests/integration/test_earnings_writes.py::test_kb5_*` (real Mongo) **Kept as documented behavior (owner D5, D-128/D-136): not fixed; the characterization test pins it.** |
| KB-6 | M | **Fixed (D-111).** `SECDataScraperApp` binds the dedup/replace collections (`_cv_*`) to a hard-coded `normalize_data`, while guidance uses `DATABASE_NAME`. With `DATABASE_NAME=staging_db` the scraper reads and deletes production collections. | `sec_scraper_cli.py` | `test_known_bug_behavior.py::test_kb6_*` |
| KB-7 | M | `_save_period_data` always raises `SignVerificationError`, so its body is unreachable while callers report success. | `normalization/.../services/quarterly_service.py:1136` | **Fixed (D6, D-134):** writes values with a verified derivation, withholds the rest with a warning. `test_kb7_fixed_*` |
| KB-11 | M | **Fixed (D-112).** `determine_quarter_from_form_and_date("10-Q/A", …)` returns `None`: amended quarterlies get no quarter. The code is duplicated in two places. | `utilities/helpers/period_utils.py:732`, `core/transformers/advanced_transformers.py:478` | `tests/characterization/test_forms_and_periods.py` |
| KB-13 | L | Earnings loop: `max_steps=0` means "use the default" (`AGENT_MAX_STEPS`), not "no steps". | `earnings_agents/agent/loop.py` | `test_kb13_*` |
| KB-15 | L | The code-fence regex in derive does not strip ```` ```json ```` fences. | `earnings_agents/agent/derive.py` | `test_kb15_*` |
| KB-17 | M | **Fixed (D-113).** Calculator: `ast.ParenExpr` does not exist, so any unsupported expression returns an `AttributeError` text instead of "Unsupported expression". | `earnings_agents/agent/tools.py:564` | `test_kb17_*` |
| KB-19 | M | **Fixed (D-114).** XBRL worker: an invalid `statement` in a message raises **after** the shared app was changed and **before** the try/restore block. The next job inherits this job's progress manager and replace flag. | `workers/queue_worker.py:220` | `tests/e2e/test_smoke_xbrl_worker.py::test_kb19_*` |
| KB-20 | L | `HIERARCHY_AGENT_ENABLED` is set in env files but read by no code (a dead flag that suggests a kill switch exists). | n/a | `test_kb20_*` |
| KB-23 | L | **Fixed (D-115).** `SECAPIClient` and the ticker resolver send a hard-coded User-Agent and ignore `SEC_USER_AGENT`. | `api/sec_client.py:57`, `utilities/helpers/ticker_resolver.py` | `tests/integration/test_sec_http_and_credentials.py::test_requests_carry_the_hardcoded_user_agent` |
| KB-24 | H | **Fixed (D-116; the `tracker.py` one in D-123).** 13 references to names that do not exist (ruff F821/F823). Each raises `NameError` when its branch runs: `cli/progress.py:149` (`Any`), `core/processors/statement_processor.py:1500-1501` (`filing_url`), `earnings_agents/cli/earnings.py:920` (`OPENAI_MODEL`), `earnings_agents/integrations/edgar.py:535` (`_edgar_get_json`, `_SUBMISSIONS_URL`), `normalization/.../database/tracker.py:105` (`e`), `normalization/.../services/normalization_service.py:2974` (`datetime` used before assignment), `sec_scraper_cli.py:2668-2678` (`total_items`, `statements_with_only_abstracts`, `saved_statements`). | listed | frozen in `ruff-baseline.toml`; `uv run ruff check --isolated --select F821,F823 .` |
| KB-25 | M (security) | Semgrep findings worth a look (the rest are false positives): unsafe XML parse `normalization/.../utils/taxonomy.py:138` (use defusedxml), subprocess with env-derived args `workers/run_all.py:86`, MD5/SHA1 in `sec_scraper_cli.py:666` and `earnings_agents/agent/memory.py:128` (probably non-security use: confirm). The 6 "credential disclosure" hits in `*/llm.py` log token COUNTS (false positives). | listed | `uvx semgrep@1.188.0 scan --config p/python .` |
| KB-26 | H (security) | 127 known advisories in 15 locked dependencies (tornado 18, pillow 42, gitpython 34, urllib3 8, pymongo 5, …). | `uv.lock` | `make security-deps` (allowlisted in `tools/quality/audit-allowlist.txt`) |
| KB-27 | M | Two independent SEC rate limiters (8 req/s each): the earnings EDGAR client (`EDGAR_RATE_LIMIT`) and the filings SEC client; four SEC request sites had no limiter at all. A process running both pipelines could exceed SEC's 10 req/s. | `src/gotham/infrastructure/sec/rate_limiter.py` | Fixed (D-131): one process-wide bucket for every SEC request, rate `EDGAR_RATE_LIMIT` (default 8). Tests: `tests/integration/test_sec_http_client.py::test_kb27_fixed_*`, `tests/unit/infrastructure/test_sec_shared_rate_limit.py`. |
| KB-28 | L | The earnings calculator (`calculate`/`compute`) answers any name, string or call with `module 'ast' has no attribute 'ParenExpr'` instead of a clear "unsupported" message (it tested a non-existent `ast.ParenExpr`). Safe (nothing is evaluated) but confusing to the model. Reproduced on purpose in C6 (D-49). | `src/gotham/application/earnings/tools.py::_earnings_unsupported_node` | `tests/harness/test_tools.py::test_calculator_outputs_per_tool` (`tests/golden/tools/calculator_outputs.json`) |
| KB-29 | L | `build_llm(provider="ollama", json_schema=...)` raises a pydantic `ValidationError`: `OllamaLLM.format` takes only `''` or `'json'`, so a schema-constrained Ollama one-shot model cannot be built. No caller passes `json_schema` today. | `src/gotham/infrastructure/llm/factory.py::build_llm` | `tests/unit/infrastructure/test_provider_requests.py::test_kb29_ollama_one_shot_rejects_a_json_schema` |

## Fixed

| ID | Fixed by | What changed | Test |
|---|---|---|---|
| KB-8 | SEC-3 (D-71) | Upload id must be `<uuid>.pdf` and stay inside `IR_TEMP_FILINGS_DIR` (symlinks resolved); a bad id is refused and dead-lettered. Was: `temporary_filing_id` from the queue message is joined to the temp dir unchecked: `../x` or an absolute path deletes files outside `IR_TEMP_FILINGS_DIR`. | `test_kb8_fixed_*` |
| KB-9 | EA-3 (D-75) | One Groq limiter behaviour: an oversize request's reservation is clamped to the TPM budget and a wait ends after 3 cycles. Was: The Groq rate limiter waits forever when a single request is estimated above the TPM budget: the worker hangs. | `test_kb9_fixed_*` |
| KB-10 | EA-4 (D-75) | Earnings uses the tool-capable `CachedLLM`; `BasicCachedLLM` deleted. Was: With `LLM_CACHE=1`, `build_chat_llm` returns a wrapper without `bind_tools`, so every agent loop crashes. | `test_kb10_fixed_*` |
| KB-18 | HAR-3 (D-76) | Both loops raise `AgentContextOverflowError` (never retryable, text "context window exceeded"); the worker dead-letters overflow texts. Was: Context-length provider errors are not in `_NON_RETRYABLE_MARKERS` (now `JOB_NON_RETRYABLE_MARKERS`), so the worker re-queues jobs that can never succeed. | `test_kb18_fixed_*` |
| KB-21 | FA-3 (D-77) | Every workflow run deletes its ADK session when it ends; the `keep_sessions` option is removed. Was: `ADKGraphRunner` keeps every session forever, so memory grows in long-lived workers. | `test_kb21_fixed_*` |
| KB-12 | HAR-4 (D-85) | A text answer is a non-resolving turn (nudged to the finalize call); JSON recovered at the end must pass `finalize_validator`. Was: The filings loop accepts JSON found in a plain-text reply **without** running `finalize_validator`. A validated agent can be bypassed. | `test_kb12_fixed_*` |
| KB-16 | HAR-7 (D-87) | Node recovery classifies the exception's type (kept by `with_hooks`); the job rule's 402 must stand alone. Was: Error recovery classifies by substring: `429` inside an accession number means "retry"; messages without a type return `None`. | `test_kb16_fixed_*`, `tests/unit/agent/test_repair.py` |
| KB-22 | HAR-10 (D-90) | The statement stays blocked (`hierarchy_plan.unresolved_statements`; the old test read a key that never existed); the agent error is now in `hierarchy_plan.agent_errors`, the finding message and an `agent_failures` record. Was: The hierarchy node swallows provider errors (e.g. context overflow) and still returns `status=hierarchy_agent_done` with no unresolved list. The statement is blocked later by the decide node, but the node status is misleading. | `tests/harness/test_context.py::test_filings_hierarchy_node_overflow_blocks_statement_and_says_why` |
| KB-14 | EA-6 (D-96) | Learnings are committed with `$push`/`$slice` keeping the newest 30; the tools now say "Noted" (staged) instead of "Remembered". Was: Company memory keeps the **oldest** 30 learnings: new ones are silently dropped while the tool still answers "Remembered". | `test_kb14_fixed_full_memory_keeps_the_newest`, `tests/unit/earnings/test_memory.py` |
