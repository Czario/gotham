# Refactor progress

Update at the end of every session: date, branch, what changed, what's next.

<!-- Newest entries first. -->

## 2026-12-21: A clear name gives the metric (D-247)

Pre-tax income, capital expenditure and revenue are found by the filing's own name when the
tag is unknown, and products and services are added up when the statement shows that they
are the whole cost. Open cases of the latest period: 160 before, 139 after, in the local
database. Found on the way and not fixed: a year's figure stored as Q4 (known-bugs).

## 2026-12-21: The keys are in use (D-246)

Branch `metric-keys` in gotham, ratio-engine, backend, frontend, admin_backend and
admin_frontend, not committed. Keys and reviews are written to the local database, the
ratio engine reads them, Compare says "Under review" or "Not reported", and the admin page
Metric Reviews settles the open cases. Comparing the figures before and after showed four
mistakes, now fixed: a margin row shared the line of the money it is made of, a part of
the cost of revenue was taken for all of it, our own totals were ignored, and net interest
income counted as interest expense. Next: load 100 new companies into a test database and
compare them with their filings.

## 2026-12-20: Debt in parts and LLM suggestions (D-245)

Branch `metric-keys`, not committed. Metrics filed in parts are added up, open cases are
kept in `metric_reviews`, and the LLM can suggest a line for them. The step is off.

Live trial with `deepseek-flash`, nothing written: of 240 metrics whose line the
arithmetic had proven and that were hidden from the model, it named the right line for
237, and one was wrong (all costs taken for the cost of revenue). On open cases its
answers change from run to run, so an admin has to confirm them. Not done: equity of the
parent where only the whole and the minority's part are filed (the engine can subtract),
and revenue of banks without a total.

## 2026-12-20: Lines say which metric they are (D-244)

Branch `metric-keys`, on top of `fix/revision-and-q4`, not committed. The catalog, the
checks, the load step and the script `give_metric_keys` are done and were dry-run on the
local database; nothing was written. Next: write the keys, let the ratio engine read them
instead of `concepts_standard_mapping`, then a screen where an admin settles the cases
without a clear line.

## 2026-12-19: Lasting line ids (D-236, D-237)

Branch `fix/revision-and-q4`, not committed. `company_lines`, the new matching
order and the reported names on values are written by a load. Not run against a
real filing, and stored rows have no ids yet: the migration and the reload come
after the code is complete in every repo. Goes with the admin merge / undo and
charts that point at `line_id`.

## 2026-12-16: Freeze guard (D-225)

Branch `feat/partial-stock-freeze`. Gotham no longer writes over
data an admin has frozen; new periods still load. Goes with the admin backend's
period snapshot for stock freezes. Not run against a real filing.

## 2026-12-15: Income breakdowns and comparatives (D-215 to D-222)

Branch `fix/income-breakdowns-and-comparatives`, not committed. General rules,
found on META: income lines take their parts from the notes (D-215), later
filings fill empty prior periods (D-216), rows split by a change of the filer's
prefix join (D-217), one sign convention per income line (D-218), a comparative
year-to-date cash flow figure keeps the stored sign and a balance is never
subtracted (D-219), a proven part sits under its line (D-220), a narrower slice
that only repeats a wider one is merged (D-221), and a breakdown row gets Q4 by
the same code as a line (D-222).

Gate: format, lint, imports, types, 3198 hermetic tests, integration, e2e and
security pass. `make check` stops at the per-file coverage floor: 15 files are
below it, and the same 15 (and one more) are below it on the commit before.

META after a reload and `--cal-q4 --upsert`: the five income statement issues
are fixed; cash cells far from their own filing 306 -> 45 (restatements and a
few unread cases); 331 Q4 breakdown cells added, none changed.

Next: coverage floors; see `known-bugs.md` KB-30 to KB-33.

## 2026-12-07: Architecture finish (owner: "first do it, split properly"), done

Goal: every `.importlinter` ignore list empty (Stage 7 standard), and split
`interface/cli/sec_scraper.py` and `application/normalization/service.py`.
Mechanism: D-140 (installed slots, `install_runtime`). One commit per step,
`make check: OK` before each.

| Step | Status | Ignored imports after (layers + ports + pipelines) |
|---|---|---|
| Harness loops + shared guidance node (D-140) | done | 57 + 55 + 0 = 112 |
| Earnings runtime (config, values store, LLM, documents, backfill) (D-141) | done | 30 + 29 + 0 = 59 |
| Filings runtime + shared SEC sources (D-142) | done | 8 + 10 + 0 = 18 |
| Normalization runtime (D-143): **all exemptions gone** | done | 0 + 0 + 0 = 0 |
| `normalization/service.py` split, 4,527 → 557 lines + 7 mixins (D-144) | done | 0 |
| `sec_scraper.py` split, 5,228 → 245 lines + app mixins and `cli_*` modules (D-145) | done | 0 |

Gate: `make check: OK`; hermetic 2673 passed, 3 skipped; TOTAL 73.9%
(floor 73.9%); import-linter 5 kept, 0 ignored imports; integration 54 passed,
2 skipped; e2e 19 passed.

Pushed `refactor/architecture` to `origin` (not merged). Open: revoke the
DeepSeek key from commit `1819290`. That commit is not in this branch, but it is
on `filings-extractor/main` on GitHub.

## 2026-12-07: Completion pass (owner: "complete all"), done

Everything left except Stage 6. Owner decisions in D-128. Order and status:

| Step | Status | Commit | Decision |
|---|---|---|---|
| Dead code / deps (deptry, vulture) | done | `f013a9d` | D-129 |
| F12 hierarchy step↔tools cycle | done | `93d2f94` | D-130 |
| KB-27 one shared SEC rate limiter | done | `ea9bd17` | D-131 |
| F8 one Mongo client factory, one SEC User-Agent default | done (run_report → F2) | `43a5cd0` | D-132 |
| D3 / SH-1 tighten the HTML-recovered gate path | done | `9e23826` | D-133 |
| D6 verified derivation (deaccumulated / Q4) + the 8 KB-2 tests | done; quarantine empty | `ba80122` | D-134 |
| C8c resume ledger behind ADK session service | done | `9281571` | D-135 |
| F2 application → ports; import-linter exemptions down | part 1: reporting, guidance, company_profile (137 → 125) `bbc5bea`; part 2: evidence, status log, progress (125 → 119); rest recorded as follow-up (owner) | `bbc5bea`, `2d0f8ec` | D-137, D-138 |
| F10 split the god files | `xbrl/parser.py` split (4,038 → 620 lines + 4 mixins); `sec_scraper.py`, `normalization/service.py` recorded as follow-up (owner) | `bd01d92` | D-139 |
| Record D5 / SEC-6b as kept behavior | done | `27a7cec` | D-136 |

Exemption counts: the "137 → 125 → 119" in D-137/D-138 count `.importlinter`
lines. Import-linter's own count is **146 → 126 ignored imports**
(layers 64, ports 60, pipelines 2).

Last gate (after `bd01d92`): `make check: OK`; hermetic 2598 passed, 3
skipped, 0 xfailed (quarantine empty); TOTAL 72.4% (floor 72.4%);
import-linter 5 kept (126 ignored imports); integration 54 passed, 2
skipped; e2e 19 passed; pip-audit clean; `make eval` 5 passed. Nothing
pushed.

**Next (owner follow-ups):**
- F2 and F10 remainders: done (D-140…D-145).
- Owner actions:
  - Rotate the DeepSeek key committed in `env.example` (`1819290`) before
    any push. (Branch since pushed; the key still needs revoking.)
  - Merge `refactor/architecture` (pushed).
  - The stray untracked file under `tests/fixtures/xbrl/tiny/` is
    deliberately not committed.
  - Check `REDIS_URL` in `.env` if it points away from localhost.
- Stage 6 (cloud) was skipped by the owner. Live evals stay for
  `make eval-live`.

## 2026-12-07: Refactor Stage 7 fixes: STOP, approved findings done

Branch `refactor/architecture`. The owner approved "go with your recommendation":
fix F1, F3, F4, F5, F6, F7, F9, F11; record F2 and F10 as follow-up; leave F8 and
F12. One commit per fix, `make check: OK` after each (outcomes in
`03-review.md` §Outcome; decisions D-117…D-127).

| Finding | Commit | Decision |
|---|---|---|
| F1 combined worker starts | `0a8fa3b` | D-117 |
| F4 root shims, `run_tests.py`, packaging | `511ce3c` | D-118 |
| F11 filings CLI `.env` | `0f74888` | D-119 |
| F9 dependencies | `ba279d5` | D-120 |
| F7 dead code | `f9476be` | D-121 (corrected in D-122) |
| F3a taxonomy lookup + 42 MB data deleted | `f8c2a87` | D-122 |
| F3b processing tracker → storage layer | `cdcce66` | D-123 |
| F3c `earnings_agents/` deleted | `4fd1a78` | D-124 |
| F3d `normalization/` folded in, package removed | `23dc401` | D-125 |
| F6 15 KB-1/KB-3 tests unquarantined | `55a50c1` | D-126 |
| F5 agent docs | `268fa10` | D-127 |

Last gate (after `268fa10`): `make check: OK`; hermetic 2514 passed, 3 skipped,
8 xfailed (the KB-2 tests, waiting on D6); TOTAL coverage 68.6% (floor 68.6%);
integration 54 passed, 2 skipped; e2e 19 passed; `make eval` 5 passed.
Nothing pushed. Before any push, the owner must rotate the DeepSeek key that
was committed in `env.example` (commit `1819290`).
Follow-up (not done): F2 (160 import-linter exemptions; route application
through `ports.py`, one pipeline per commit, exemption count as a ratchet),
F10 (split the god files). Left as is: F8, F12.
Next: owner review of the Stage 7 fixes. The plan has no further stage.

## 2026-12-07: Refactor Stage 7 (final self-review): STOP, findings listed

Owner approved Stage 5 and started Stage 7 ("yes, start Stage 7").
Findings by severity in `docs/refactor/03-review.md` (F1 critical; F2–F4 high;
F5–F9 medium; F10–F12 low). Nothing fixed yet: waiting for the owner to approve
findings by ID. `deptry`/`vulture` were not run (download refused); local
equivalents used (see 03-review.md).
Next: fix only the approved findings, one commit each, `make check` after each.

## 2026-12-06: Refactor Stage 5 (harness fixes): STOP, waiting for the owner

Owner OK for Stage 5 ("continue").
2026-12-07: resumed after the machine was off (owner: start it again). The
restart had cleared Playwright's Chromium shell (68 gate failures: the SEC
gate fails closed since SH-2/SH-3) and stopped Docker; restored with
`uv run playwright install --only-shell chromium` and Docker Desktop, then
`make check` green. The interrupted SEC-4 step was verified and committed. Order from `02-plan.md` §5; one
`fix(...)!: ... [behavior change]` commit each; before/after in decisions.

| Item | Before → after | Decision | Commit |
|---|---|---|---|
| SEC-3 (KB-8) | queue-supplied upload id joined unchecked, file read and deleted → `<uuid>.pdf` only, resolved path jailed, bad id dead-lettered | D-71 | `cb57e09` |
| SEC-2 | URLs fetched with no scheme/host/IP rule, redirects unchecked, no size cap, `"sec.gov" in url` → https + public addresses only (optional host allow list), every hop checked, curl pinned, browser route guard, 50 MB cap | D-72 | `d61e62c` |
| FA-1 | `--fix-hierarchy` applied LLM merges (deleting values) and overwrote placements unchecked → dry run by default; `--apply` writes only a validated plan after a backup; restore function | D-73 | `16b9c23` |
| FA-2 | hierarchy step deleted polluted rows before the gate and swallowed errors; failed read seeded a fresh tree → deletions recorded and done in persist only for allowed statements, reported; failed read raises to the degraded path | D-74 | `b8e775d` |
| EA-3 / EA-4 (KB-9, KB-10) | earnings limiter deadlocked on an oversize request; `LLM_CACHE=1` broke every earnings agent loop → one limiter behaviour, one tool-capable cache wrapper | D-75 | `b0513ea` |
| HAR-3 (KB-18) | overflow became a plain provider error and the earnings worker retried it → `AgentContextOverflowError`, non-retryable, dead-lettered | D-76 | `28260e4` |
| FA-3 (KB-21) | filings workflows kept one ADK session per run forever → session deleted after every run; option removed | D-77 | `6ca3a23` |
| SH-2 | static HTML silently rendered in an unsandboxed Chromium as root / on sandbox failure → `REQUIRE_CHROMIUM_SANDBOX` (default on): no fallback, startup aborts | D-78 | `474636a` |
| SH-3 | Chromium unable to start only logged at startup, then every value withheld → probe raises and startup stops; `withheld_ratio` in the receipt, ERROR above 50% | D-79 | `8cc5c9e` |
| OBS-1 | no token/latency/cost/model tracking → `UsageRecord` per model call with a run id; workers store them in `llm_usage`; optional `LLM_PRICES` | D-80 | `3037db4` |
| OBS-2 | prompts, replies and tool results never stored → `TranscriptRecord` per loop run (messages, tool I/O, usage, prompt hash, outcome); workers store them in `agent_transcripts` | D-81 | `8bd8e6c` |
| OBS-3 | failed/retried/dead-lettered jobs left no record; `earnings-failures` read a dead collection → run record per terminal job state in `pipeline_runs` (shared run id); CLI reads it | D-82 | `d37efef` |
| EVAL-1 | held: needs ≈50 real documents run live (`make eval-live`, keys, cost) and owner-labelled expected outputs; cannot be produced offline without inventing expectations. OBS-2 transcripts (`agent_transcripts`) now capture each run's inputs/replies for building cases | — | — |
| HAR-1 | history only grew until the provider refused → token estimate + `LLM_CONTEXT_TOKENS` budget; consumed tool results stubbed oldest first; typed overflow before sending | D-83 | `e8843e1` |
| HAR-2 | Ollama window 4096 < prompts (silent truncation) → default 32768, refused below 16384, agent budget capped to the window | D-84 | `80c38b2` |
| HAR-4 (KB-12) | a text reply with `{`/"finalize" ended the loop and skipped the validator; earnings recovery missed `__evidence__` → nudged to finalize; recovered JSON validated; nested-object recovery | D-85 | `1639a80` |
| HAR-6 | no job deadline or budget; a hung job was never recovered → `job_budget` checked before every model call and step, `JobBudgetExceededError` dead-lettered, heartbeat stops past the deadline | D-86 | `aa61899` |
| HAR-7 (KB-16) | recovery matched message substrings (429 in accession numbers; type patterns never matched; stale markers) → exception-type classification, markers cleared | D-87 | `7e57478` |
| HAR-8 | persist (deletes before writes) was retried by recovery → run once; the job retry restarts the filing | D-88 | `159c705` |
| HAR-9 | orphan guidance thread (cancelled on one route only, no join timeout, no run context) → BackgroundTask: context copy, stop event, cancel on every END, 600 s join | D-89 | `ad6498c` |
| HAR-10 (KB-22) | hierarchy swallowed errors (deadline included) and identity check failed open → `agent_failures` records, fatal errors re-raised, agent error in plan/finding, identity fails closed (retryable) | D-90 | `2d10a80` |
| HAR-15a | no output cap on any request → `LLM_MAX_OUTPUT_TOKENS` (8192) on every provider path; Ollama budget reserves it | D-91 | `b8728ee` |
| HAR-15b | finalize/hierarchy/extract tools took JSON in a string → typed array/object schemas, validated before the tool runs; strings still parsed | D-92 | `421b6aa` |
| HAR-16 | Gemini/missing model → every agent silently "no result" → ConfigError, workers refuse to start, job dead-lettered | D-93 | `b91ef90` |
| HAR-17 | DeepSeek reasoning_content dropped in thinking-mode tool loops → kept and sent back with the tool-calling turn | D-94 | `391c9c9` |
| HAR-14 | dev cache key ignored bound tools → tools' schema digest in the key | D-95 | `d6379f1` |
| HAR-11 / HAR-12 / HAR-13 | **held** — prompt/context changes need live evals (with EVAL-1) | D-95 | — |
| EA-6 (KB-14) | memory written mid-run, in the period prompt, oldest kept → staged, committed after save with provenance/expiry, `$push`/`$slice`, out of the period agent | D-96 | `4e48a1f` |
| SEC-1a | filer text undelimited in tool results; findings in decide's system prompt → framed untrusted results + rule; findings in the user turn | D-97 | `1657f2f` |
| SEC-1b | cited evidence lines never checked → deterministic check, `evidence_verified` + medium `evidence_not_in_source` finding | D-98 | `9476db7` |
| SEC-4 | model regex in profile `grep` (ReDoS) → bounded patterns, literal fallback, 2,000-char line bound | D-99 | `0e7de6f` |
| SEC-5 | provider error bodies (may echo keys) logged, published and raised unmasked; no egress policy → one redactor (registered keys + key shapes) for loop errors and every log record; `docs/egress-policy.md` | D-100 | `f0fc645` |
| SEC-6a | tool permission marks never checked; dead `AGENT_MODE` promised approvals → registry refuses ungranted tools (`destructive` needs an explicit run grant); flag deleted | D-101 | `79d7821` |
| CONC-1a | write phases of one company could overlap across workers/pipelines → per-company lease lock (Redis in workers, in-process default) around filings persist, earnings save and Q4; busy lock = retryable failure, nothing written | D-102 | `4e6654b` |
| CONC-1b | hierarchy plan written over stored rows that changed after it was read → per-statement fingerprint recorded at the hierarchy read, re-checked under the lock in persist; mismatch = retryable failure, nothing written | D-103 | `317e64f` |
| CONC-2 | thread-local hooks lost in the hierarchy pool and ADK thread; per-loop diagnostics handler cross-reported → hooks are context variables, `bind_context` at both thread hand-offs, one shared reference-counted diagnostics handler | D-104 | `7d26bbd` |
| CONC-3 | ledgers appended under a thread lock only; resume index cached per process and keyed by accession only → locked O_APPEND line writes, index reads new complete lines each query, `resume_version` (pipeline source digest) required for a skip | D-105 | `79896e4` |
| CONC-4 | unlocked ticker-map load published before the Mongo overrides (wrong CIK for a concurrent reader); fixed retry sleep → locked load published when complete; retry delay doubles per attempt (cap 300 s, ±20% jitter) | D-106 | `002ee44` |
| OBS-4 | audit.jsonl unrotated; curl trace at INFO; status loggers missing from the run log → locked size rotation (50 MB x 5), trace at DEBUG, status records handed to root file handlers | D-107 | `9c46ff4` |
| OBS-5 | no tracing; ADK spans had no provider → `OTEL_TRACING=1` installs a provider writing JSON-lines spans (`OTEL_TRACES_FILE`); `gotham.job` span per job with ADK spans nested; OTLP exporter TODO (cloud stage) | D-108 | `8403380` |
| FA-5 (KB-20) | 9 phantom flags (env.example / Settings / config exports read by nothing) → deleted; KB-20 test fixed to scan real code | D-109 | `9274989` |
| EVAL-2 | tests kept dead code alive → 11 dead functions/constants deleted with their tests (25 test-only names reviewed; ports, errors, accessors, entry point and SecHttpClient kept with reasons); live parsers gained tests so no floor dropped | D-110 | `6269342` |
| KB-6 | scraper dedup/--replace collections hard-coded to `normalize_data` while writes go to `DATABASE_NAME` → both use `DATABASE_NAME` | D-111 | `b7cd738` |
| KB-11 | amended 10-Q got no quarter → 10-Q/A treated as 10-Q | D-112 | 7bf4250 |
| KB-17 | calculator returned a ParenExpr AttributeError → names the unsupported expression | D-113 | 6004d87 |
| KB-19 | invalid statement leaked job settings to the next job → validated before the app is changed | D-114 | 5058426 |
| KB-23 | SEC requests ignored SEC_USER_AGENT → every SEC request site uses it (caller defaults kept when unset) | D-115 | e32d3a6 |
| KB-24 | 12 undefined names (NameError/UnboundLocalError) → fixed or dead code deleted; F821/F823 out of the ruff baseline | D-116 | `fcbde5c` |
| SEC-6b | concept promotions hard-delete a concept row in every run, no approval → **held: owner decision** (default on, or approval required) | — | — |
| EA-2 → EA-1 | held: needs owner decision D5 (which deletes default paths may do) | — | — |

**Stage 5 STOP (2026-12-07).** All items not held are committed. Last gate at
`fcbde5c`: `make check: OK` (unit 2489 passed, 3 skipped, 23 xfailed;
coverage 67.1% ≥ floor; import-linter 5 kept; integration 58 passed, 2
skipped; e2e 19 passed; audit/semgrep/gitleaks passed); `make eval` 5 passed.
Waiting for the owner:
- Held decisions: SEC-6b (concept promotions), EA-2 → EA-1 (D5; KB-4/KB-5),
  KB-7 / NS-1 (D6), SH-1 (D3), EVAL-1 and HAR-11/12/13 (live evals, cost),
  KB-27 (merge the two SEC rate limiters; changes throughput, D-46).
- Still pinned as known bugs: KB-13, KB-15, KB-29.
- Owner actions: rotate the DeepSeek key committed in `env.example`
  (commit `1819290`) before any push; decide about the untracked transcript
  file in `tests/fixtures/xbrl/tiny/` (not committed, not read).
- Noted for Stage 7 (not fixed here): `interface/cli/earnings.py` still imports
  the legacy `earnings_agents.nodes.detect` (tracked; plan said delete, DEAD-11);
  coverage `source` in `pyproject.toml` lists removed packages; the
  `ruff-baseline.toml` row for the removed `tracker.py`.
Next: on approval, Stage 7 (final self-review; findings by severity, fix only
approved ones).

## 2026-12-05: Refactor Stage 4 C8 (orchestration on ADK), in progress

Owner OK for C8 ("continue with C8").
- C8a: earnings, filings, guidance-only and company pipelines on the ADK
  workflow engine (`harness/orchestration/workflow.py`); LangGraph removed as
  a direct dependency; orchestration characterization recorded first (D-55).
- C8b: old runner and fake built-in tools deleted; shared tools in
  `harness/tools/builtin.py`; stock audit calls the loop directly (D-56).
- C8d: provider HTTP requests recorded per provider and client (D-57); KB-29 found.
- C8e: own `Tool` type in `harness/tools/schema.py`; no LangChain tools left in `src` (D-58).
- C8f1: own message types in `harness/models/messages.py` (D-59).
- C8f2: SDK clients in `infrastructure/llm/clients.py`; `langchain*` and `langgraph` dependencies dropped (D-60).
- C9: one `parse_llm_json` in `harness/models/llm_json.py`, per-caller options, KB-15 kept (D-61).
- C10: provider and loop errors carry domain types; text retry rules in `harness/orchestration/failure_rules.py`, KB-16/18 kept (D-62).
- C11a–b: form-type sets in `domain/forms.py` (annual set stays in `domain/periods/fiscal.py`); CIK helpers recorded (4 different rules), guidance-store pair moved to `domain/forms` (D-63).
- C11c: `earnings_agents/registry.py` merged into `infrastructure/sec/ticker_resolver.py`, behaviour kept (D-64).
- C11d: period-label helpers in `selectors.py` delegate to `PeriodClassifier`; differing validator kept (D-65).
- C11e–f: `domain/concepts/aliases.py` (exact-copy alias groups), polluted-path rules in `row_identity`, `labels.label_match_key`, `infrastructure/xbrl/arelle_logging.py` (D-66). C9–C11 done: STOP for review.
- C12a: `mda.resolve_html_dir` replaces 5 copies; 3 application modules off the env exception list (D-67).
- C12b: evidence and company profile take User-Agent/LLM gate/HTML dir from callers; env exception list empty; credential-read contract test (D-68).
- C13: one Redis progress publisher (earnings_agents/progress.py deleted), interface/workers/base.py (status write, flags, consume loop), one blocking Redis client factory (D-69).
- C14: domain/earnings/deaccumulate.py holds the one quarterly subtraction used by all four live sites; per-pipeline rules kept and listed for Stage 5 (D-70). Stage 4 done except C8c (held).
- C8c (ledger as an ADK SessionService): held for the owner, see the C8 STOP notes.

## 2026-12-05: Refactor Stage 4 C7 (agent loop on ADK), done; STOP

Owner OK for C7 ("continue with C7").
- C7a: `harness/context/assembly.py` builds the loops' messages; 2 prompt
  exceptions removed (D-52).
- C7b: ADK engine (`harness/loop/agent.py`, `policies.py`) with filings and
  earnings policies; parity suite and contract suite green on both engines;
  full suite and evals green with ADK as default (D-53).
- C7c: legacy loop bodies deleted; ADK checked against 32 loop goldens
  recorded from the legacy loops; `make eval` 5 passed (D-54).
- STOP (plan: after C7). Next: C8, orchestration on ADK; drop LangGraph and
  LangChain (native ADK models replace the transcript model; tool schemas).

## 2026-12-05: Refactor Stage 4 C6 (tools) — STOP (tools/context)

Go-ahead for C6 given by the owner ("complete implementation as planned").
- C6a: shared `ToolRegistry` + `cap_tool_result` used by both loops (D-48).
- C6b: one safe arithmetic evaluator for the three calculator tools (D-49, KB-28).
- C6c: shared document-navigation helpers for MD&A, earnings and company-profile tools (D-50).
  Also pinned `ticker_resolver`'s load-once cache: its coverage depended on
  test order (another test filling the cache first) and fell below its floor.
- C6d: `permissions.py` declared (memory tools `write`, rest `read`; enforced in
  Stage 5 SEC-6); `schema.py` deferred to C7 (D-51).

**Next:** STOP (tools/context) — owner OK before C7 (agent loop → ADK
`LlmAgent` + `LoopPolicy`; prompts rendered by `harness/context`).

## 2026-12-05: Audit of the second agent's S3.7–C5 commits, and fixes

**Audit result.** Verified OK: S3.7–S3.15 moves byte-identical (only
documented `# nosemgrep` comments added); no coverage floor lowered; no test
skipped or xfailed; C1 config values identical under 4 env profiles; C4 close
semantics; S3.16 deletions had no live importers. Problems found:
- Gate red at 4e078ec (total 59.6% < 60.0%, 5 files below floor).
- F7: C5 regression in the earnings chat fallback (D-45).
- F2: C1 left env reads in 5 application modules (TEMPORARY_EXCEPTIONS "→ C1").
- F5: C2 logging bootstrap has no per-entry-point handler test; F8: C2/C3
  shared modules (`configure`, `SecHttpClient`) have no production caller.
- F9: `EDGAR_RATE_LIMIT` is ignored since C3 (shared limiter is fixed at 8/s).
- F1: no API golden for `gotham.domain.earnings.period`; F6: the KB-9 test
  builds its own limiter instead of checking the production one.

**Done:**
- `a4f45e7` gate green again with characterization tests (floors untouched);
  de-flaked a retry test that recorded another thread's `time.sleep` calls.
- F7 fixed with a failing test first (D-45).
- F9 fixed: EDGAR keeps its own `EDGAR_RATE_LIMIT` bucket (D-46, KB-27).
- F6: the KB-9 test now also checks the production limiters in `factory`
  (earnings `admit_oversize=False`, filings `True`, rpm/tpm from config).
- F1: API golden for `gotham.domain.earnings.period` (38 modules); every
  signature equals the pre-move `earnings_agents.agent.period` golden.
- F5/F8 (logging): entry points now use `configure_basic` (D-47), pinned by
  handler snapshots. F8 (SEC): `SecHttpClient` still has no caller; callers
  migrate in Stage 5 with KB-23 (their retry policies differ today).
- F2 deferred to C12: removing the application env reads needs a settings
  port wired in `interface/composition.py`; adding import-linter ignores is
  not allowed.

## 2026-12-05: Refactor Stage 4 C5: ADK BaseLlm providers + harness model registry (Stage 4 STOP 2)

**Done** (decisions D-44):
- Added `src/gotham/harness/models/registry.py` (`ModelSpec`, `ModelCapabilities`,
  `ModelRegistry`) — pure harness layer with zero provider SDK imports (98.4% coverage).
- Added unified ADK `BaseLlm` provider layer in `src/gotham/infrastructure/llm/`:
  - `litellm_models.py` (`GothamLiteLlm(LiteLlm)` for DeepSeek/Groq/Ollama/OpenAI/Anthropic + one-shot adapters)
  - `gemini.py` (`build_gemini_adk_llm` returning ADK `Gemini` + `GeminiInvokeAdapter`)
  - `rate_limit.py` (shared `GroqRateLimiter`; KB-9 pinned via `admit_oversize=False` until Stage 5)
  - `cache.py` (shared `CachedLLM` + `BasicCachedLLM`; KB-10 pinned until Stage 5)
  - `factory.py` (`resolve_model_spec`, `build_adk_llm`, `build_llm`, `build_chat_llm`)
- Deleted duplicate `filings_llm.py` and `earnings_llm.py` (-1,082 lines) and their
  old API goldens; shrunk `.basedpyright/baseline.json` (-1 file).
- Added request-level & unit tests in `tests/unit/infrastructure/test_llm_providers.py`
  and new API goldens for `factory` and `registry`.

**`make check` + `make eval`:** OK. 412 files formatted; ruff clean; import contracts
5 kept; 25 architecture tests; basedpyright 0 errors; `make test` 1536 passed,
3 skipped, 23 xfailed; coverage 60.0% (floor 59.1% → raised to 60.0%;
`infrastructure/llm` jumped 36.4% → 92.3%); integration passed; e2e 18 passed;
`make eval` 5 passed; pip-audit no new advisories; semgrep clean; gitleaks passed.

**Next:** Stage 4 STOP 2 (provider) — await user OK before continuing to C6
(tool execution → `harness/tools`), then C7 (agent loop → ADK `LlmAgent` + `LoopPolicy`).

## 2026-12-05: Refactor Stage 4 C4: centralized MongoDB and Redis client factories

**Done** (decisions D-43):
- Added `src/gotham/infrastructure/storage/mongo/client.py` (`get_mongo_client`,
  `create_mongo_client`, `get_database`, `close_all_clients`) with a thread-safe
  process-wide cache, `Settings` defaults, and `pymongo.MongoClient`-monkeypatch
  bypass for test isolation.
- Unified Redis client creation in `src/gotham/infrastructure/storage/redis/client.py`
  and delegated `redis/queue.py::get_redis_client` to it.
- Migrated `earnings_docs`, `earnings_values`, `filings_guidance`, `guidance_store`,
  `validation_reports`, `ticker_resolver`, `config/mongodb.py`, and
  `application/earnings/q4.py` (dropping `q4 -> config.earnings` from `.importlinter`).
  Kept KB-6 pinned in `sec_scraper.py` until Stage 5.
- Added 6 unit tests in `tests/unit/infrastructure/test_storage_clients.py`.

**`make check`:** OK. 406 files formatted; ruff clean; import contracts 5 kept;
25 architecture tests; basedpyright 0 errors; `make test` 1529 passed,
3 skipped, 23 xfailed; coverage 59.1% (floor 59.0% → raised to 59.1%);
integration passed; e2e 18 passed; pip-audit no new advisories; semgrep clean;
gitleaks passed.

**Next:** C5 (LLM providers → ADK `BaseLlm` adapters + model registry), then Stage 4 STOP 2 (provider).

## 2026-12-05: Refactor Stage 4 C3: unified SecHttpClient & shared SEC rate limiter (Stage 4 STOP 1)

**Done** (decisions D-42):
- Added `src/gotham/infrastructure/sec/http.py` (`SecHttpClient`) wrapping
  `requests.Session` with the process-wide `_global_rate_limiter`, per-caller
  `User-Agent`, and exponential backoff retries on 429/5xx/`RequestException`
  (honoring `Retry-After`).
- Retired the duplicate `_TokenBucket` in `src/gotham/infrastructure/sec/edgar.py`
  so filings and earnings share the single SEC rate limiter (`RateLimiter as _TokenBucket`,
  `_global_rate_limiter as _EDGAR_RATE_LIMITER`).
- Added 4 FakeHttp integration tests in `tests/integration/test_sec_http_client.py`
  covering shared rate-limiter usage, per-caller `User-Agent`, 429/503 retries,
  404 non-retry, and `edgar._edgar_get` retry/limiter behavior.

**`make check`:** OK. 404 files formatted; ruff clean; import contracts 5 kept;
25 architecture tests; basedpyright 0 errors; `make test` 1523 passed,
3 skipped, 23 xfailed; coverage 59.0% (floor 58.9% → raised to 59.0%);
integration passed; e2e 18 passed; pip-audit no new advisories; semgrep clean;
gitleaks passed.

**Next:** Stage 4 STOP 1 — await user OK before continuing to C4 (Mongo/Redis
client factory) and C5 (ADK `BaseLlm` providers & model registry).

## 2026-12-05: Refactor Stage 4 C2: unified logging bootstrap

**Done** (decisions D-41): Added `configure(...)`, `StatusLoggingHandler`, and
`get_status_logger(...)` to `src/gotham/infrastructure/observability/logging.py`,
exposed `configure_logging` from `src/gotham/interface/composition.py`, migrated
`service.py` and `quarterly.py`, and deleted the duplicate
`normalization_logging.py` (285 lines removed). Pinned handler snapshots in
`tests/unit/infrastructure/test_logging_bootstrap.py`.

**`make check`:** OK. 402 files formatted; ruff clean; import contracts 5 kept;
25 architecture tests; basedpyright 0 errors; `make test` 1519 passed,
3 skipped, 23 xfailed; coverage 58.9% (floor 58.7% → raised to 58.9%);
integration passed; e2e 18 passed; pip-audit no new advisories; semgrep clean;
gitleaks passed.

**Next:** C3 (`SecHttpClient`), then Stage 4 STOP 1.

## 2026-12-05: Refactor Stage 4 C1: centralized typed Settings

**Done** (decisions D-40):
- Added `src/gotham/infrastructure/config/settings.py` (`Settings` frozen
  Pydantic model, `SecretStr` for API keys, `env_bool`/`env_str`, and explicit
  `profile="filings"` vs `profile="earnings"` defaults), pinned first by 22
  tests in `tests/unit/infrastructure/test_settings.py`.
- Delegated `infrastructure/config/{filings,earnings}.py` to `Settings.from_env`
  while preserving all module-level constants.
- Removed direct `os.getenv`/`load_dotenv` calls from 5 infrastructure modules
  (`mda`, `edgar`, `ticker_resolver`, `audit_log`, `session_ledger`) and deleted
  all 5 entries from `TEMPORARY_EXCEPTIONS` in `tests/architecture/test_layer_rules.py`.

**`make check`:** OK. 402 files formatted; ruff clean; import contracts 5 kept;
25 architecture tests; basedpyright 0 errors; `make test` 1516 passed,
3 skipped, 23 xfailed; coverage 58.7% (floor 58.6% → raised to 58.7%);
integration passed; e2e 18 passed; pip-audit no new advisories; semgrep clean;
gitleaks passed.

**Next:** C2 (logging bootstrap once in `interface/`), C3 (`SecHttpClient`),
then Stage 4 STOP 1.

## 2026-12-05: Refactor S3.17: remove alias stubs, switch tests to gotham.*, enable no-legacy-imports (Stage 3 complete)

**Done** (decisions D-39):
- Deleted all 147 alias stubs, 6 retired shims, 32 empty legacy `__init__.py`s,
  `src/gotham/_compat.py`, and `tests/support/moves.py` (187 files removed).
- Rewrote 151 files across `src/gotham/`, `tests/`, and `normalization/tests/`
  to import and patch `gotham.*` directly.
- Replaced `tests/architecture/test_compat_alias.py` with a guard asserting
  `gotham._compat` is gone and zero `alias_module(` stubs remain.
- Re-keyed all 37 public API goldens in `tests/golden/api/` to `gotham.*`.
- Enabled the 5th import-linter contract `no-legacy-imports` (`gotham` never
  imports legacy packages; 3 ignored top-level edges for the 5 Stage-4-held-back
  modules).
- Added unit tests for `gotham.infrastructure.xbrl.transformers` and
  `gotham.interface.workers.run_all` (`tests/unit/infrastructure/test_xbrl_transformers.py`).

**`make check` + `make eval`:** OK. 400 files formatted; ruff clean; import
contracts **5 kept**; 25 architecture tests; basedpyright 0 errors; `make test`
1494 passed, 3 skipped, 23 xfailed; coverage 58.6% (floor 58.6%); integration
passed; e2e 18 passed; pip-audit no new advisories; semgrep clean; gitleaks
passed; `make eval` 5 passed (replay).

**Next:** Stage 3 is complete! Ready for **Stage 4** (C1: Config → `Settings`,
C2: Logging bootstrap once in `interface/`, C3: `SecHttpClient`, then STOP).

## 2026-12-05: Refactor S3.16: delete verified dead code

**Done** (decisions D-38): Deleted 13 grep-verified dead modules (plus 1
test-only test file `test_sec_filing_classifier.py` and 1 dead-module test in
`test_statement_quarter_loading.py`): `cli/main.py`,
`data_access/mongodb_repositories.py`, `database/config/schema_base.py`,
`database/repositories/repositories.py`, `db/mongo/repositories.py`,
`core/filing_processor.py`, `core/extractors/{dimensional_standardizer,fact_identifier}.py`,
`utilities/{sec_filing_classifier,logging/filing_failure_logger}.py`,
`filings_agent/agent/number_utils.py`, `normalization/{main.py,src/data_normalization_service/cli.py}`.
Shrank `ruff-baseline.toml` (-4 files) and `.basedpyright/baseline.json` (-1 file).
Kept reachable candidates with live callers (`earnings_agents/nodes/detect.py`,
`tracker.py`, `taxonomy.py`, `mongodb_dimensional_config.py`).

**`make check`:** OK. 586 files formatted; ruff clean; import contracts 4 kept;
34 architecture tests; basedpyright 0 errors; `make test` 1497 passed,
3 skipped, 23 xfailed; coverage 58.6% (floor 57.5% → raised to 58.6%);
integration passed; e2e 18 passed; pip-audit no new advisories; semgrep clean;
gitleaks passed.

**Next:** STOP 6 (owner review). Then S3.17 (remove all alias stubs, switch test
imports to `gotham.*`, re-group tests by layer, turn on "no legacy imports"
contract — completes Stage 3!).

## 2026-12-05: Refactor S3.15: interface layer (CLIs, workers, scripts, composition root)

**Done** (decisions D-37):
- Moved 12 modules byte-identical (except import lines and 2 inline `# nosemgrep`
  comments on pre-existing KB-25 findings in `sec_scraper.py` and `run_all.py`)
  into `src/gotham/interface/{cli,workers,scripts}/`.
- Added `src/gotham/interface/composition.py` + unit tests (`tests/unit/interface/`).
- Updated all 9 `[project.scripts]` entries in `pyproject.toml` (and
  `tests/characterization/test_cli_surface.py`) to point to `gotham.interface.*`;
  all 8 CLI `--help` goldens passed byte-identical.
- Added unit tests for `backfill_guidance_period_type`, `filings_cli`, and
  `run_logger` (`tests/unit/interface/test_scripts_and_filings_cli.py`).

**`make check`:** OK. 600 files formatted; ruff clean; import contracts 4 kept;
34 architecture tests; basedpyright 0 errors; `make test` 1518 passed,
3 skipped, 23 xfailed; coverage 57.5% (floor 57.4% → raised to 57.5%);
integration passed; e2e 18 passed; pip-audit no new advisories; semgrep clean;
gitleaks passed.

**Next:** S3.16 (delete verified dead code DEAD-1…14), then STOP 6.

## 2026-12-05: Refactor S3.14: shared use cases and application ports

**Done** (decisions D-36):
- Moved 4 modules byte-identical (except import lines) with `make move`:
  `shared/guidance.py` → `application/guidance/extraction.py`,
  `shared/company_profile.py` → `application/company_profile/agent.py`,
  `shared/run_report.py` → `application/reporting/run_report.py`,
  `core/processors/q4_calculator.py` → `application/xbrl_ingest/q4.py`.
- Added `src/gotham/application/ports.py` (11 runtime-checkable `Protocol`s +
  13 unit tests in `tests/unit/application/test_ports.py`, 100% covered).
- Deferred splitting `SECDataScraperApp` out of `sec_scraper_cli.py` to Stage 4
  (moves whole into `interface/cli/` in S3.15 so coverage floor & baselines stay
  intact).

**`make check`:** OK. 582 files formatted; ruff clean; import contracts 4 kept;
34 architecture tests; basedpyright 0 errors; `make test` 1505 passed,
3 skipped, 23 xfailed; coverage 57.4% (floor 57.4%); integration passed;
e2e 18 passed; pip-audit no new advisories; semgrep clean; gitleaks passed.

**Next:** S3.15 (`interface/{cli,workers,scripts}` + `composition.py` +
`pyproject.toml` console scripts), S3.16 (delete dead code DEAD-1…14), then STOP 6.

## 2026-12-05: Refactor S3.13: earnings pipeline into application

**Done** (decisions D-35): 19 modules moved byte-identical (except import lines
and 1 inline `# nosemgrep` on KB-25 non-security SHA1 dedup key in `memory.py`)
with `make move`: `{state,graph,backfill}.py`, `integrations/q4.py`,
`agent/{pipeline,period,indexer,prompts,tools,industry,memory,deaccumulate,derive}.py`,
and `nodes/{fetch,check,concepts,save,save_guidance,q4}.py` →
`src/gotham/application/earnings/`. Added the 4th import-linter contract
`pipelines-are-independent` (`filings` ⊥ `earnings`, 1 pre-existing ignored edge
`earnings.pipeline -> filings.steps.guidance` until S3.14/C8). Zero new
`TEMPORARY_EXCEPTIONS`. Kept back: `cli/*` → S3.15, `nodes/detect.py` → S3.16,
`progress.py` → C13, `registry.py` → C11.

**`make check` + `make eval`:** OK. 572 files formatted; ruff clean; import
contracts 4 kept; 34 architecture tests; basedpyright 0 errors; `make test`
1492 passed, 3 skipped, 23 xfailed; coverage 57.4% (floor 57.4%); integration
passed; e2e 18 passed; pip-audit no new advisories; semgrep clean; gitleaks
passed; `make eval` 5 passed (replay).

**Next:** STOP 5 (owner review). Then S3.14 (`guidance`, `company_profile`,
`reporting`, `xbrl_ingest`, `application/ports.py`), S3.15 (`interface/` CLIs,
workers, scripts, `composition.py`), S3.16 (delete dead code), then STOP 6.

## 2026-12-05: Refactor S3.12: filings pipeline into application and legacy ADK runner into harness

**Done** (decisions D-34): 29 modules moved byte-identical (except import lines)
with `make move`:
- `adk/{harness,builtin_tools}.py`, `recovery.py` →
  `harness/orchestration/{legacy_runner,legacy_builtin_tools,recovery}.py`
- `tools/guidance_tools.py` → `harness/tools/documents.py`
- `{state,graph,company_graph,batch}.py`, `agent/{prompts,guidance,hierarchy_prompts}.py`,
  `nodes/*`, `tools/{filing,hierarchy,html_table,review,xbrl}_tools.py` →
  `application/filings/`
Pre-existing infrastructure/prompt edges and 2 env reads recorded in Stage 3
ratchets. Kept back: `presenter.py` → S3.15, `agent/number_utils.py` → S3.16.

**`make check`:** OK. 550 files formatted; ruff clean; import contracts 3 kept
(41 / 35 ignored imports); 34 architecture tests; basedpyright 0 errors;
`make test` 1492 passed, 3 skipped, 23 xfailed; coverage 57.4% (floor 57.3% →
raised to 57.4%); integration passed; e2e 18 passed; pip-audit no new advisories;
semgrep clean; gitleaks passed.

**Next:** S3.13 (earnings pipeline into `application/earnings/`), then STOP 5.

## 2026-12-05: Refactor S3.11: normalization services into application

**Done** (decisions D-33): 9 modules moved byte-identical (except import lines)
with `make move`: `normalization_service`, `quarterly_service`,
`comparative_extractor`, `companyfacts_reconciliation`, `duplicate_prevention`,
`restatement_{backfill_service,evidence_engine}`, `revision_tracker` →
`src/gotham/application/normalization/`; `utils/progress.py` →
`src/gotham/infrastructure/observability/normalization_progress.py`.
`data_normalization_service/__init__.py` switched to lazy `__getattr__` for
`FinancialNormalizationService` to avoid a circular import when `service.py`
imports legacy `tracker.py`/`taxonomy.py` (pinned by `test_compat_alias.py`).
Pre-existing infrastructure/I/O edges and 2 env reads recorded in Stage 3
ratchets. Stub package stays until S3.17.

**`make check`:** OK. 509 files formatted; ruff clean; import contracts 3 kept
(20 / 18 ignored imports); 34 architecture tests; basedpyright 0 errors;
`make test` 1492 passed, 3 skipped, 23 xfailed; coverage 57.3% (floor 57.2% →
raised to 57.3%); integration passed; e2e 18 passed; pip-audit no new advisories;
semgrep clean; gitleaks passed.

**Next:** S3.12 (filings pipeline into `application/filings/` + legacy ADK runner
into `harness/orchestration/`), S3.13 (earnings pipeline into
`application/earnings/`), then STOP 5.

## 2026-12-05: Refactor S3.10: agent loops into harness

**Done** (decisions D-32): `filings_agent/agent/loop.py` →
`src/gotham/harness/loop/filings_loop.py` and `earnings_agents/agent/loop.py` →
`src/gotham/harness/loop/earnings_loop.py` moved byte-identical with `make move`
(12 production importer files rewritten; identity alias stubs preserve all test
patch targets). Pre-existing violations recorded in Stage 3 ratchets: 4
`harness.loop -> infrastructure.{config,llm}` edges in `.importlinter`
(`ignore_imports`, removed in C1/C5/C7) and 2 `SystemMessage(...)` calls in
`TEMPORARY_EXCEPTIONS` (`prompt`, removed in C7).

**`make check` + `make eval`:** OK. 498 files formatted; ruff clean; import
contracts 3 kept (4 ignored imports); 33 architecture tests; basedpyright 0
errors; `make test` 1491 passed, 3 skipped, 23 xfailed; coverage 57.2%
(floor 57.2%); integration passed; e2e 18 passed; pip-audit no new advisories;
semgrep clean; gitleaks passed; `make eval` 5 passed (replay).

**Next:** STOP 4 (owner review — agent loop). Then S3.11 (normalization into
`application/normalization/` + remove separate `data-normalization-service`
package), S3.12 (filings into `application/filings/`), S3.13 (earnings into
`application/earnings/`), followed by STOP 5.

## 2026-12-05: Refactor S3.9: LLM providers, observability, and tracing hooks

**Done** (decisions D-31): 10 modules moved byte-identical (except import lines
and 6 inline `# nosemgrep` comments on KB-25 token-count debug logs) with
`make move`:
- `filings_agent/llm.py` → `infrastructure/llm/filings_llm.py`
- `earnings_agents/llm.py` → `infrastructure/llm/earnings_llm.py`
- `utilities/helpers/{error_handling,logger_config}.py`,
  `normalization/.../core/logging_config.py`, `shared/run_logger.py`,
  `filings_agent/{audit,session}.py`, `earnings_agents/filelog.py` →
  `infrastructure/observability/{error_handling,logging,normalization_logging,run_logger,audit_log,session_ledger,run_log_file}.py`
- `shared/hooks.py` → `harness/tracing/hooks.py`
Two pre-existing env-reading files (`audit_log.py`, `session_ledger.py`) listed
in `TEMPORARY_EXCEPTIONS` until C1/C8.

**`make check`:** OK. 495 files formatted; ruff clean; import contracts 3 kept;
33 architecture tests; basedpyright 0 errors; `make test` 1491 passed,
3 skipped, 23 xfailed; coverage 57.2% (floor 57.2%); integration passed;
e2e 18 passed; pip-audit no new advisories; semgrep clean; gitleaks passed.

**Next:** STOP 3 (owner review — provider layer). Then S3.10 (agent loops into
`harness/loop/`), followed by STOP 4.

## 2026-12-05: Refactor S3.8: SEC HTML verification gate into infrastructure

**Done** (decisions D-30): `shared/sec_html_sign.py` moved byte-identical (zero
edits) with `make move` to `src/gotham/infrastructure/verification/sec_html_gate.py`
(11 production importer files rewritten; alias stub preserves old path). Zero
layer-rule exceptions needed.

**`make check`:** OK. 482 files formatted; ruff clean; import contracts 3 kept;
33 architecture tests; basedpyright 0 errors; `make test` 1491 passed,
3 skipped, 23 xfailed; coverage 57.2% (floor 57.2%); integration passed;
e2e 18 passed; pip-audit no new advisories; semgrep clean; gitleaks passed.

**Next:** S3.9 (LLM providers, observability, tracing hooks), then STOP 3.

## 2026-12-05: Refactor S3.7: XBRL parsers into infrastructure

**Done** (decisions D-29):
- Added an offline golden extraction & presentation snapshot test
  (`tests/characterization/test_xbrl_extraction_golden.py`) against a tiny
  self-contained 10-K fixture (`tests/fixtures/xbrl/tiny/`), verified
  deterministic across hash seeds.
- Moved 9 XBRL modules byte-identical except import lines with `make move`:
  `core/extractors/{xbrl_parser,sec_presentation_extractor,sec_data_extractors,dimensional_data_extractor,dimensional_filters,dimensional_context_filters}.py`,
  `core/processors/statement_processor.py`,
  `core/transformers/{advanced_transformers,data_transformers}.py` →
  `src/gotham/infrastructure/xbrl/`. Zero layer-rule exceptions needed.
- Added `tests/characterization/test_sec_client_fallbacks.py` so `ticker_resolver`
  and `SECAPIClient` error-handling branches do not depend on xdist worker order.

**`make check`:** OK. 480 files formatted; ruff clean; import contracts 3 kept;
33 architecture tests; basedpyright 0 errors; `make test` 1491 passed,
3 skipped, 23 xfailed; coverage 57.2% (floor 54.2% → raised to 57.2%);
integration passed; e2e passed; pip-audit no new advisories; semgrep clean;
gitleaks passed.

**Next:** S3.8 (SEC HTML verification gate, move only), S3.9 (LLM providers,
observability, tracing hooks), then STOP 3.

## 2026-12-05: Refactor S3.6: SEC and document adapters into infrastructure

**Done** (decisions D-28): 9 modules moved byte-identical except import lines
(27 importer files rewritten): `utilities/sec_rate_limiter.py`,
`utilities/sec_url_detector.py`, `utilities/helpers/ticker_resolver.py`,
`api/sec_client.py` (→ `sec/submissions.py`), earnings `integrations/edgar.py`
→ `infrastructure/sec/`; earnings `integrations/{http,html,playwright}.py`
(→ `documents/{http_fetch,html,browser_fetch}.py`), `filings_agent/mda.py` →
`infrastructure/documents/`. Three env-reading files listed in the layer-rule
exceptions until C1/C4. Kept back: `earnings_agents/registry.py` → C11.

**`make check`:** OK. 468 files formatted; ruff clean; import contracts 3 kept;
33 architecture tests; basedpyright 0 errors; `make test` 1487 passed,
3 skipped, 23 xfailed; coverage 54.2% (floor 54.2%); integration 50 passed,
2 skipped; e2e 18 passed; pip-audit no new advisories; gitleaks passed.

**Next:** STOP 2 (owner review). Then S3.7 (XBRL), S3.8 (SEC gate), S3.9.

## 2026-12-05: Refactor S3.5: storage adapters into infrastructure

**Done** (decisions D-27): 12 modules moved byte-identical with `make move`
(33 importer files rewritten): normalization repos → `storage/mongo/
normalization_repos.py`; earnings `integrations/{normalize,guidance,mongo,
redis}` → `storage/mongo/{earnings_values,earnings_guidance,earnings_docs}`,
`storage/redis/client.py`; `shared/guidance_store.py`, `filings_agent/
{reports,integrations/guidance}.py` → `storage/mongo/`; `db/redis/queue.py`,
`worker_progress.py` → `storage/redis/{queue,progress}.py`; dimensional Mongo
config → `storage/mongo/`; `mongodb_config.py` → `config/mongodb.py` (reads
env). The double-loaded normalization repos are now one module (ARCH-3).
Kept back: `earnings_agents/progress.py` (imports the CLI) → C13.

**`make check`:** OK. 457 files formatted; ruff clean; import contracts 3 kept;
33 architecture tests; basedpyright 0 errors; `make test` 1487 passed,
3 skipped, 23 xfailed; coverage 54.2% (floor 54.1% → raised); integration 50
passed, 2 skipped; e2e 18 passed; pip-audit no new advisories; gitleaks passed.

**Next:** S3.6 (SEC HTTP + documents into infrastructure), then STOP 2.

## 2026-12-05: Refactor S3.4: config modules into infrastructure

**Done** (decisions D-26):
- Moved byte-identical with `make move`: `filings_agent/config.py` →
  `infrastructure/config/filings.py`; `earnings_agents/config.py` →
  `infrastructure/config/earnings.py`; normalization `core/config.py` →
  `infrastructure/config/normalization.py`. 46 production files' imports
  rewritten, incl. 14 that bind the module itself (same name, same object).
- Same `.env` is found after the move (dotenv walks up from the module's
  folder); pinned by `tests/characterization/test_config_env_lookup.py`.
- Move tool: module-binding rewrites; refusals now happen before any change
  (they used to leave a half-done move); dry runs list import rewrites.

**`make check`:** OK. 442 files formatted; ruff clean; import contracts 3 kept;
33 architecture tests; basedpyright 0 errors; `make test` 1487 passed,
3 skipped, 23 xfailed; coverage 54.1% (floor 54.1%); integration 50 passed,
2 skipped; e2e 18 passed; pip-audit no new advisories; gitleaks passed.

**Next:** S3.5 (Mongo/Redis storage into infrastructure), S3.6, then STOP 2.

## 2026-12-05: Refactor S3.3: statements, concepts, filings rules, earnings math into the domain

**Done** (decisions D-25):
- Moved with `make move`, byte-identical except import lines:
  normalization `core/models.py` → `domain/statements/models.py`;
  `core/row_identity.py` → `domain/concepts/row_identity.py`;
  `core/concept_canonicalization.py` → `domain/concepts/canonical.py`;
  `utils/hierarchy.py` → `domain/concepts/hierarchy.py`;
  `utils/label_cleaning.py` → `domain/concepts/labels.py`;
  `filings_agent/hierarchy/identity.py` → `domain/concepts/hierarchy_identity.py`;
  `core/processors/derived_concepts.py` → `domain/concepts/derived.py`;
  `filings_agent/decision.py` → `domain/filings/decision.py`;
  `filings_agent/validation/*` (12 modules) → `domain/filings/validation/`;
  `earnings_agents/agent/{currency,scale}.py` → `domain/earnings/`.
- Cut out of impure modules (old module re-exports, same objects):
  `canonical_statement_type` → `domain/statements/statement_type.py`;
  `DetectedPeriod` + period parsers → `domain/earnings/period.py`
  (18 production import sites now skip the period agent).
- Not domain (they do I/O): `agent/deaccumulate.py`, `agent/derive.py` → S3.13.
- Domain purity contract now forbids all legacy packages; a planted violation
  is reported BROKEN.
- Public-API golden made move-aware (`tests/support/moves.py`); 37 goldens
  unchanged; a planted signature change is still caught.
- New tests: statement type table, period re-export identity, period answer
  parser/rules (38), Arelle line-item objects (2), partial-move re-exports.

**`make check`:** OK. 437 files formatted; ruff clean; import contracts 3 kept;
33 architecture tests; basedpyright 0 errors; `make test` 1476 passed,
3 skipped, 23 xfailed; coverage 54.1% (floor 53.7% → raised); integration 50
passed, 2 skipped; e2e 18 passed; pip-audit no new advisories; gitleaks passed.

**Next:** STOP 1 (owner review). Then S3.4 (config modules to infrastructure).

## 2026-12-05: Refactor S3.2: forms, periods, errors into the domain layer

**Done** (decisions D-22, D-23, D-24):
- Tooling first: `make move` (`tools/quality/move.py`) does the `git mv`, writes
  the alias stub, re-keys the ruff/basedpyright/coverage ratchets, rewrites
  production importers to the new path and re-wraps them. Coverage floors are
  per file (185 files). The whole repo was formatted once (`85f2bba`, listed in
  `.git-blame-ignore-revs`; formatting only, proven by AST comparison).
- Moved (code identical except 3 relative-import lines):
  `cli/forms.py` → `domain/forms.py`; `utilities/helpers/period_utils.py` →
  `domain/periods/fiscal.py`; `period_selectors` → `periods/selectors.py`;
  `period_normalizer` → `periods/normalizer.py`; `fiscal_year_extractor` →
  `periods/fiscal_year_extractor.py`; `filings_agent/period.py` →
  `periods/filing_period.py`. 27 production import sites rewritten; tests
  unchanged (they use the old paths through the stubs).
- New: `domain/errors.py` (typed hierarchy + `is_retryable`, 17 tests first).
- Deferred: `domain/sec_urls.py` → C11, `domain/numbers.py` → C9/C11 (they pull
  single functions out of larger modules).
- Mistake caught and fixed before it left the machine: a test commit swept in a
  staged unrelated deletion; the last two local commits were rebuilt.

**`make check`:** OK. 403 files formatted; ruff clean; import contracts 3 kept;
31 architecture tests; basedpyright 0 errors; `make test` 1413 passed,
3 skipped, 23 xfailed; coverage 53.7% (floor 53.5% → raised); integration 50
passed, 2 skipped; e2e 18 passed; pip-audit no new advisories; gitleaks passed.

**Next:** S3.3 (statements, concepts, filings decision/validation, earnings
math into the domain), then STOP 1.

## 2026-12-05: Refactor S3.1: src layout + old-path aliases

**Done** (decisions D-20, D-21): `gotham` is now installed from `src/` by the
project's packaging (`[tool.setuptools.packages.find] where = [".", "src"]`);
the 9 console scripts are unchanged (checked in the built wheel). The repo-root
`__init__.py` is deleted (it shadowed `src/gotham`). `gotham._compat.alias_module`
keeps old import paths working as the same module object; 9 tests in
`tests/architecture/test_compat_alias.py` (written first; they also check every
stub in the repo).

**`make check`:** OK. ruff clean; import contracts 3 kept; 31 architecture
tests; basedpyright 0 errors; `make test` 1370 passed, 3 skipped, 23 xfailed,
coverage 53.5% (floor 53.5%); integration 50 passed, 2 skipped; e2e 18 passed;
pip-audit no new advisories; gitleaks passed.

**Next:** make the location-keyed ratchets follow moves (`tools/quality/move.py`,
per-file coverage floors), then S3.2.

## 2026-12-05: Refactor Stage 2: layer rules encoded (branch `refactor/architecture`)

**Done** (S2.1, S2.2; decisions D-18, D-19):
- `AGENTS.md` "Architecture rules" rewritten: layer table, hard rules, naming,
  where new code goes, product rules, legacy section. A short `AGENTS.md` in each
  of `src/gotham/{domain,harness,application,infrastructure,interface}/`.
  `CLAUDE.md`/`GEMINI.md` still only point to `AGENTS.md`.
- `src/gotham/` skeleton (5 empty layer packages). `src` is put on the path by
  `pytest.ini`, `pyrightconfig.json` and the Makefile until S3.1.
- `make lint-imports` = import-linter (`.importlinter`: 3 contracts) + AST rules
  (`tests/architecture/test_layer_rules.py`: provider SDKs, environment reads,
  prompt building; 22 tests including self-tests of the checker). Each contract
  was shown to fail on a planted violation. Part of `make check` and the pre-push hook.
- Coverage made deterministic (`concurrency = ["thread", "greenlet"]`, D-18) and
  14 characterization tests for paths that only ran in background threads.
  Floor raised (total 53.4 → 53.5). `coverage-floor-update` no longer gives
  packages with 0 statements a floor (an empty layer measures 100%, which would
  block the first move into it).
- Environment note: the Playwright Chromium shell had disappeared from
  `~/Library/Caches/ms-playwright`; `make setup` (or
  `uv run playwright install --only-shell chromium`) reinstalls it. Without it,
  41 gate tests fail.

**`make check` (real output, tail):**
```
All checks passed!                                   (ruff)
Layers (each layer imports only the layers below it) KEPT
Domain does no I/O and uses no agent or LLM framework KEPT
Application and harness reach the outside only through ports KEPT
22 passed in 0.71s                                   (tests/architecture)
0 errors, 0 warnings, 0 notes                        (basedpyright)
1359 passed, 3 skipped, 23 xfailed in 47.41s         (make test)
TOTAL                                                      53.5%   53.4%
50 passed, 2 skipped in 7.67s                        (integration, Docker)
18 passed in 19.83s                                  (e2e)
No known vulnerabilities found, 127 ignored          (pip-audit, allowlist)
gitleaks (commits on this branch)....................Passed
make check: OK
```

**Next:** Stage 3, step S3.1 (src-layout packaging, alias helper with tests
first). STOP after S3.3 (STOP 1).

## 2026-12-05: Refactor Stage 1: plan approved

**Done:** `docs/refactor/02-plan.md` written and approved by the owner. It holds the
target architecture, the folder tree, the old → new mapping for every source
file, duplicate groups, a fix for every audit §B issue, and the ordered steps
S0, Stage 2 (S2.1–2.2), Stage 3 (S3.1–3.17), Stage 4 (C1–C14), Stages 5–7, with
checkboxes. Decisions D-14 (single `src/gotham` package), D-15 (Google ADK
only), D-16 (CD via Make, superseded), D-17 (Stage 6 cloud readiness
skipped by the owner; the plan goes Stage 5 → Stage 7).

**Next:**
1. S0: commit the test foundation + quality gates on `test-foundation`
   (waiting for owner confirmation), merge to `main`, branch `refactor/architecture`.
2. Stage 2 (S2.1, S2.2): layer rules in AGENTS.md + per-layer AGENTS.md,
   import-linter in `make check`, then commit.
3. Open owner decisions D3–D6 (plan §6) are needed only before the steps named there.

## 2026-12-05: Quality gates (branch `test-foundation`, uncommitted)

**Done:** `make setup` (deps + git hooks), `make check` (format-check, lint,
typecheck, test, test-integration, test-e2e, security), pre-commit/pre-push hooks,
CONTRIBUTING.md, Dependabot, PR template, CODEOWNERS (placeholder team), ratchet
baselines (D-10…D-13). `make check` exit 0; hooks verified with `pre-commit run`.
New known bugs: KB-24 (13 `NameError`s), KB-25 (Semgrep), KB-26 (127 dep advisories).

**Open / needs the owner:**
- A real DeepSeek key was committed in `env.example` (commit `1819290`, 2026-06-30)
  and is still in git history: rotate it, then add its fingerprint to `.gitleaksignore`.
- Replace `@Czario/gotham-maintainers` in `.github/CODEOWNERS` with real owners.
- The disk was full during this session (Docker Desktop stopped). Docker tests
  were last verified green before that; re-run `make test-integration` once Docker is back.

**Next:** the refactor brief (Stage 1: `docs/refactor/02-plan.md`, then STOP for approval).

## 2026-12-05: Test foundation (branch `test-foundation`, uncommitted)

**Done** (no source code changed; see decisions D-1…D-9):
- Hermetic pytest setup: `pytest.ini`, `tests/support/plugin.py` (env isolation, network
  and provider guards, markers, quarantine, `--update-golden`), shared fixtures.
- Harness kit: `ScriptedChatModel`, record/replay cassettes, golden files, FakeHttp,
  mongomock/fakeredis fixtures, testcontainers fixtures (Mongo 7, Redis 7).
- New suites (all green, stable over 3 repeated runs):
  - characterization: CLI help, public API signatures (37 modules), form/period
    tables, KB tests
  - harness: loop contract run against BOTH loops, tools, context and prompt goldens
  - integration: Redis queue (fake + real), earnings writes (real Mongo), SEC HTTP,
    credentials
  - e2e: filing graph, earnings worker, XBRL worker
  - evals: 5 golden tasks, replay and live modes
- `make test` (everything except evals) = 1316 passed, 3 skipped, 23 quarantined xfail,
  ~2.5 min. Coverage floor recorded: total 53.3% (`tests/coverage_floor.json`).
- `docs/refactor/known-bugs.md`: KB-1…KB-23.

**Next:**
1. Un-quarantine KB-1 (inject `ScriptedChatModel` in those 10 graph tests), KB-2, KB-3.
2. Raise coverage in risky, low-coverage areas before refactoring them:
   `earnings_agents/cli` (29.7%), `workers` (40.2%), `normalization/.../database`
   (33.3%), `core` (22.1%).
3. Add lint (ruff) and typecheck (pyright) to `make check`, then git hooks and CI.
4. Record real-provider cassettes and run `make eval-live` to get a model baseline.
5. TODO: browser E2E for the SEC sign verifier (`requires_browser`) is not written yet.
6. Fix the H-severity bugs first: KB-5, KB-8, KB-9, KB-10, KB-4.

## Cash flow fixes (2026-12-08)

- Q2/Q3 values no longer withheld; `--latest` loads prior quarters first (D-146).
- Same-label lines are no longer merged. AAPL FY2026: 26 concepts per quarter.
- Cash balances, free cash flow, mid-year lines and segments done (D-147).
- `make check`: OK (2700 passed, 3 skipped; integration 54; e2e 19).
- Checked live: AAPL FY2025 Q1-Q4 and FY2026 Q1-Q3, MSFT and MU FY2026 Q1-Q3.

## Hierarchy placement (2026-12-08)

- Every concept insert now has a path and order_key (D-148).
- Checked live on AAPL with the agent working and with it forced to fail.
- `--fix-hierarchy --apply` now repairs default placements (it may add group
  headings for segment members; restore removes them). Checked live on AAPL.
- Renamed "restated" to "revised" and migrated stored fields (D-149).
- Revisions: pass after each load, Q4 and earnings keep the reason, reclassification needs the line (D-150).
- Revisions: keep known reasons and admin edits; FORMAL_RESTATEMENT name restored (D-151).
- Revisions: recast categories, amendment, 4.02 window and sign rules (D-152).
- Revisions: split-adjusted EPS kept as STOCK_SPLIT revisions (D-153).
- Filings stored compressed only (D-154).
- 8-K/6-K documents stored compressed for audit (D-155).
- Every stored value has its filing stored; audit opens the document holding the value (D-156).
- Manual trigger: --latest or complete-history load for 10-K/10-Q (D-157).
- Clean progress logs: per-call chatter moved to the live status (D-158).
- Filings load oldest first; the after-load revision pass is removed, --fill-revised kept (D-162).
- Filings agent loop replies to invalid tool calls; no more DeepSeek 400 (D-163).
- Agents no longer asked to fix stored defects; breakdown agent starts only on real cost splits (D-164).
- Filing-agent LLM requests capped at 120 s with one retry; "still waiting" log; clearer live bars (D-165).
- Non-inline-XBRL filings skipped before the agents; hierarchy merges remembered as aliases (D-166).
- A failed XBRL download fails the filing instead of starting HTML extraction (D-167).
- custom: members and line items no longer treated as grouping headers (D-168).
- Inline facts without an id verified by concept and context; a skipped --url filing exits 0 (D-169).
- Values the SEC gate cannot verify are saved, marked unverified; non-inline-XBRL filings no longer skipped (D-170).
- Untagged statement rows with a value saved as custom:<Label>; rows without a value not written, except grouping headers (D-171).
- One [source] line per case says where a filing's numbers come from and how they were checked, in the CLI and worker logs (D-172).
- End-of-run report: summary table only in the CLI and worker log; full lists stay in gotham_run_reports (D-173).
- D-174: unfinished hierarchy agent keeps the stored tree (renames applied); new member never reuses a stored path
- D-175: decide_mapping never merges NetIncomeLoss/ProfitLoss (net income family)
- D-175 addendum: label fallback in find_existing no longer folds ProfitLoss into NetIncomeLoss
- D-176: statement-less amendment (Part III only) is skipped, not failed
- D-177: 10-Q/A routed to quarterly collections (is_quarterly_form, 27 sites); CLI existence checks still exact 10-Q
- D-177 addendum: CLI period checks treat 10-Q/A as quarterly; ADM 10-K/A and CVX 10-Q/A verified
- D-178: admin UI + worker support for --fill-revised and --profile-only (queue flags fill_revised/profile_only)
- D-179: --fill-revised reads plain-HTML / no-XBRL filings like the normal load; per-step progress text; FY list in the admin summary
- D-180: filing HTML is always downloaded when not local; missing page after download = filing fails and retries (not saved unverified)
- D-180 addendum: every filing's HTML is fetched up front (_ensure_filing_html); 3 tests
- D-181: transient SEC failures are remembered, retried in rounds, left filings keep the worker job open and resume only them; CLI + admin log text
- D-182: worker clears concept/period/tracker caches at the start of each job (stale ids after data deleted behind it)
- D-183: admin dialog latest-revised follows lineage + stale-value warning; repair_stale_revised_values script (dry run by default)
- D-184: Q4 weighted shares and EPS by concept kind; net income alias guard in find_existing; repair_net_income_aliases script
- D-185: check-company (income statement integrity across periods), post-load data check line in CLI and worker log
- D-186: disclosure axes (concentration risk, related party, other commitments) dropped from statement breakdowns; member merge pending
- D-187: counterparty axis read as segment, same-meaning members merged at write, repair_dimension_rows script
- D-188: dimension repair made safe across companies (214 merges dry run), survey of breakdown rows
- D-189: per-filing breakdown coverage check in persist ([coverage] line, breakdowns_missing in receipt)
- D-190: balance sheet parenthetical role merged into the balance sheet (class-of-stock breakdowns)
- D-191: hard-coded CIK->ticker map removed (SEC resolver), neutral names, cross-namespace match by local name
- D-192: wrapper axes never name a breakdown (general rule replaces the counterparty-axis special case)
- D-193: company-stage merge of one breakdown stored under two axes (same member, same numbers)
- D-194: PERIOD_LLM_PROVIDER / PERIOD_LLM_MODEL route period detection to its own model
- D-195: ollama ignores hosted role models; switch by LLM_PROVIDER + MODEL_NAME only
- D-196: provider and model names come only from .env, no code defaults
- D-197: routed loops budgeted by their own provider; OLLAMA_NUM_CTX 65536
- D-198: decide_mapping refuses to merge differently named breakdown members
- D-199: a breakdown row per slice (signature in the bundle key), facts routed by slice
- D-200: end-of-load data check removed; check_company script remains
- D-201: run summary shows only deleted / inserted / updated and guidance; replace counts are real
- D-202: tax-sign-aware net income check; balance identity includes redeemable preferred stock
- D-203: dimensional member path follows its grouping header's stored path
- D-204: note lines that add up to a balance sheet line at every date become its parts, nested (PP&E, inventory, accrued and other liabilities, debt)
- D-205: new rows (and members) follow their parent row's stored path
- D-206: a row the hierarchy agent moves takes its stored subtree along
- D-207: --cal-q4 (default skip / --upsert / --replace); Q4 matches lines by label under the same parent
- D-208: label fallback and aliases never merge two lines of the same filing (accrued inventory vs inventory)
- D-209: validation_reports, pipeline_runs, llm_usage, agent_transcripts, agent_failures and run_reports removed with their writers
- D-210: filings ledger writer and the restated-rename script (with its backup collections) removed
- D-211: the opening cash line repeats the closing tag; it is dropped and derived (closing - change), now for fiscal years too
- D-212: breakdown members match by name across axes, then label, then LLM; D-193 merge runs and merges renamed members with equal numbers when the LLM agrees
- D-213: newest filing names a merged row, older concept names go to aliases; one module (row_naming) does it for every merge path
- D-214: a member without a grouping header matches the single stored row of the same slice that has one (and the reverse)
- D-223: queue worker jobs are recorded for the admin's Gotham console like `main` runs; the stored-hierarchy-changed check logs which rows differ
- D-224: the SEC gate only corrects signs; no verification marks or withholding. Next: decide whether companyfacts gap fills should be written again
- D-226: 8-K / 6-K worker jobs are recorded for the Gotham console; the worker container reaches Ollama on the host. Next: queue again the 8-K jobs that failed with "Connection refused" (in `sec:filings:dlq:8k`)
- D-227: LLM provider, model and Ollama address come only from `.env`; workers refuse to start on a missing or half-set one
- D-228: an agent-decided match (`_concept_target`) follows D-213 too: a newer filing renames the row, the old tag becomes an alias. Rows already renamed by the old behavior are not rewritten
- D-229: a figure a later filing reports for an empty past period is stored as a revision with no as-reported figure. Next: repair script for values filled under D-216
- D-230: --fill-revised also fills empty past cells as revisions
- D-231: --fill-aliases (CLI and worker) records the concept names stored filings used as aliases. Next: name_history and reported_as on values
- D-232: name_history on concept rows (Gotham load, --fill-aliases, admin merge). Next: reported_as on values, stock_serve and UI
- D-233: a comparative keeps its filed sign unless it is printed in the other convention; going back to the original figure clears the revision. Next: reload the companies whose values the old rule turned
- D-234: 8-K / 6-K Q4 of weighted shares and EPS follows D-184; the "ShareOutstanding" tag counts as weighted shares
- D-235: the concept id cache lasts one filing, so every filing of a load can name its rows
- D-238 / D-239: one mapping per metric; the source-database batch, `DatabaseTracker` and the `concept_aliases` no-op are removed
- D-240: every load ends with one path per row
- D-241: `migrate_line_ids.py` moves the stored rows, admin merges and charts to line ids. Dry run on the local database: 334,701 rows get an id, 2,037 charts convert, 43 of them have rows to pick by hand. Next: apply it (after `sankey-repair`), run `merge-mapping-labels` and the ratio engine, then delete both one-time tools
- D-242: chart themes point at metric keys; `migrate_theme_metrics.py` converted the local themes (80 of 102, 28 of them again once Selling and Marketing had a metric). Next: in production run it after `merge-mapping-labels` and `seed-mappings`
- D-243: `migrate_line_ids.py --verify`, a `--report` folder check, and `production-migration.md` (rehearsed on a restore of the original data). Next: run it on production in that order
- D-248 to D-251: time limit per filing, line linking in batches, Q4 for lines linked during a save, line ids after an earnings release. Next: reload JPMorgan in default mode on the machine that has 21 of 69 filings; upgrade pillow and drop GHSA-rr9w-vmjp-9cg9 from the audit allowlist once a fixed version is out; KB-35
- D-252: the guidance agent is told to finalize before its last step; a run without a result is an error, not `empty`. Next: check the other agents that end at their step limit (breakdown recovery, hierarchy)
- D-253 to D-343: faults found by loading one company from 2012: lost filings after a save conflict, restated values lost to one bad figure, Q4 from another line's quarters, merged lines counted twice, split and empty rows, metrics lost after a tag change, lines merged in the middle of a year, share counts in thousands, signs of filings without inline tags, quarters restated in part, lines that change their place. Next: load a company from scratch and check it; decide whether capital leases stay in `operating_lease_noncurrent` (the same list is in the ratio engine and both backends)
- D-344: `split_adjusted` beside each share figure, Q4 from known splits, the script `adjust_stock_splits`. Next: rebuild Q4 and run the script on stored data, then let the ratio engine (growth, multiples), both backends and both frontends read the field
- D-345: every load checks `company_lines.breakdown_of` against the place and the figures of the row; parked rows are no parents. Next: run the script `settle_breakdown_links` on stored data (dry run first), then KB-37
