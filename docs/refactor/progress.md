# Refactor progress

Update at the end of every session: date, branch, what changed, what's next.

<!-- Newest entries first. -->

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
