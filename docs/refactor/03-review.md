# 03 — Stage 7 final self-review (2026-12-07)

Checked against `02-plan.md` §Stage 7 at commit `edfe06f` (`make check: OK`,
`make eval` 5 passed). Findings by severity; **none fixed yet**: each waits for
the owner's approval (by ID).

How it was checked: `git ls-files` against the §2 mapping table; grimp import
graph (strongly connected components at package and module level; modules
with no importer); `.importlinter` exemption counts; grep for SDK imports,
`MongoClient(`, `load_dotenv`, env reads; declared dependencies vs imports in
`src` (installed metadata); xfail/skip markers; doc path references.
`deptry` and `vulture` were not run (download refused in this session); the
local checks above stand in for them.

## Critical

**F1. The combined worker does not start.** `docker-compose.yml` builds the
`worker` target, whose `CMD` is `python -m workers.run_all`; that module moved
to `gotham.interface.workers.run_all` in S3.15, and `run_all` itself launches
`workers.queue_worker` and `earnings_agents.cli.worker`, neither of which
exists. Evidence: `uv run python -m workers.run_all` → `No module named
workers.run_all`; `import workers.queue_worker` / `earnings_agents.cli.worker`
→ `ModuleNotFoundError`. No test covers `run_all` (no importer).
Fix: CMD → `gotham.interface.workers.run_all`; children →
`gotham.interface.workers.{xbrl_worker,earnings_worker}`; a test that every
Dockerfile `CMD` module and every `run_all` child imports.

## High

**F2. The layer rules hold only through exemptions.** `.importlinter` has 160
`ignore_imports` (layers 79, no-I/O 73, pipelines 6, legacy 2): 119
application→infrastructure, 8 harness→infrastructure, 6 harness→application,
3 application→interface. Every layer is in one package-level import cycle;
11 of the 12 Protocols in `application/ports.py` have no user (only
`company_lock` uses one). The §1 target ("application talks to the outside only
through ports") is not reached. This is Stage-4-sized work, not a review fix.
Options: (a) a follow-up stage, one pipeline per commit, exemption count as a
ratchet; (b) accept and document the current state.

**F3. Legacy code is still live and tracked.** `normalization/` (24 files,
installed as the separate `data-normalization-service` package and copied by
the Dockerfile): `database/tracker.py` and `utils/taxonomy.py` are imported by
`application/normalization/service.py`; the 42 MB `us-gaap-taxonomy/` data it
reads; 4 scripts never moved to `interface/scripts/`; docs; 5 tests under
`normalization/tests` (2 duplicate `tests/unit/normalization`).
`earnings_agents/nodes/detect.py` is imported by `interface/cli/earnings.py`.
Plan: S3.11/S3.16/S3.17. Also: `tracker.py:125` still has the F821 (`e`) that
D-116 wrongly said had left with the package (latent: `ensure_indexes` is
never True); D-116 and KB-24 need that correction.
Fix: move tracker/taxonomy (+ data) and detect into `src/gotham`, move
scripts/docs/tests, drop the package, the path source and the 2 exemptions.

**F4. Broken root shims and stale packaging.** `worker_10kq.py`,
`redis_worker.py`, `redis_queue.py` point at modules that no longer exist and
are installed via `[tool.setuptools] py-modules`; `run_tests.py` (DEAD-12);
`stocks_download.txt` (empty); `packages.find` includes `earnings_agents*`;
coverage `source` lists removed packages. Fix: delete them; trim pyproject.

## Medium

**F5. AGENTS.md describes the old layout.** The intro ("until each file has
moved") and "Legacy code (until it moves)" name `sec_scraper_cli.py`,
`worker_10kq.py`, `core/`, `filings_agent/`, `db/` … and the separate
normalization package. It also cites `.basedpyright/baseline.json`.
`src/gotham/application/AGENTS.md` cites `interface/composition.py` with a
wrong relative path. Fix: rewrite those sections for the current tree.

**F6. 23 quarantined tests (strict xfail).** 9 KB-1 ("needed a live LLM";
the fake LLM exists now), 5 KB-3 (stale expectations: amendment forms,
DeepSeek timeout 240, fixtures), 9 KB-2 (gate rejects derived values; waits
on D6). Fix: rewrite the 14 KB-1/KB-3 tests; KB-2 stays until D6.

**F7. Dead code still present.** `infrastructure/xbrl/parser.py`
export/demo path (~1,250 lines: `export_to_json`, `export_to_excel`,
`extract_and_export_enhanced`, `__main__`; DEAD-2 in the plan);
`infrastructure/sec/http.SecHttpClient` (kept for KB-23 in D-110; KB-23 was
fixed without it, now no importer); `storage/mongo/dimensional_config.py`
(test-only; plan: delete if unused); `domain/concepts/hierarchy_identity.py`
and `domain/periods/selectors.py` (no production importer; to verify).

**F8. Duplicates left.** 8 `MongoClient(` constructions outside
`storage/mongo/client.py`, one in the application layer
(`application/reporting/run_report.py`); 5 different SEC User-Agent default
strings (all overridable since D-115; one default constant would do); two SEC
rate limiters (KB-27, held for the owner).

**F9. Dependencies.** Declared, never imported: `streamlit`, `xlrd`.
Imported directly but only installed transitively: `opentelemetry` (added in
OBS-5), `numpy`, `urllib3`, `pypdfium2`, `typing_extensions`, `soupsieve`.
Fix: drop the two, declare the six.

## Low

**F10. God files remain.** `xbrl/parser.py` 5,385 lines, `cli/sec_scraper.py`
5,355, `normalization/service.py` 5,103 (plan: split the service in Stage 7).
Large; recommend deferring past this review (F7 removes ~1,250 parser lines).

**F11. `filings_cli.py` loads `.env` from its own folder**
(`src/gotham/interface/cli/.env`, a path left by the move); harmless because
the config modules load `.env` from the working directory. Fix: remove it.

**F12. One module-level import cycle:** `application.filings.steps.hierarchy`
↔ `application.filings.tools.hierarchy` (function-level import).

## Checked, no finding

- `make check` green; coverage 67.1% ≥ floor; no baseline grew in Stage 5.
- Provider SDKs (`litellm`, `openai`, `ollama`, `anthropic`) imported only in
  `infrastructure/llm/`; `harness` imports only `google.genai.types` (allowed).
- No env reads in `domain`, `harness`, `application`.
- `CLAUDE.md` and `GEMINI.md` are pointers to `AGENTS.md`, consistent.

## Outcome (owner: "go with your recommendation")

| ID | Result |
|---|---|
| F1 | Fixed `0a8fa3b` (D-117): Dockerfile CMD and `run_all` children are `gotham.interface.workers.*`; test checks every CMD and child. |
| F2 | **Follow-up work**, not done. 160 `ignore_imports` remain; `AGENTS.md` now states this and forbids new entries. |
| F3 | Fixed in four commits: `f8c2a87` (taxonomy lookup + data deleted, D-122), `cdcce66` (tracker moved, its F821 deleted, D-123), `4fd1a78` (`earnings_agents/` deleted, D-124), `23dc401` (`normalization/` folded in, package removed, D-125). |
| F4 | Fixed `511ce3c` (D-118). Correction: the shims did work, and `stocks_download.txt` was not empty (moved to `data/reference/`). |
| F5 | Fixed `268fa10` (D-127). Correction: `.basedpyright/baseline.json` exists; that reference was right. |
| F6 | Fixed `55a50c1` (D-126). Correction: 15 tests (10 KB-1 + 5 KB-3), not 14; KB-2 is 8, not 9. |
| F7 | Fixed `f9476be` (D-121; 924 parser lines, not ~1,250, D-122). |
| F8 | Left as is (owner). |
| F9 | Fixed `ba279d5` (D-120). |
| F10 | **Follow-up work**, not done. |
| F11 | Fixed `0f74888` (D-119). |
| F12 | Left as is (owner). |
