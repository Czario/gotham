# AGENTS.md — Gotham working rules

These rules apply to everyone who works on this repo: AI coding agents of any kind and humans.
This file is the **single source of truth**. `CLAUDE.md`, `GEMINI.md` and
`docs/agents/*` only point here or add tips for one tool. They never override these rules.

## Project overview

Gotham is a pipeline that ingests SEC EDGAR data. It extracts financial statements
(10-K, 10-Q, 20-F, XBRL) and earnings and guidance (8-K, 6-K, IR PDFs), normalizes them,
and stores them in MongoDB. Jobs are distributed through Redis workers. See `README.md` for
CLI usage and flags.

## Architecture rules

- **Entry points:** `sec_scraper_cli.py` (`uv run main`), `worker_10kq.py`
  (`sec-scraper-worker`), `earnings_agents/cli/` (`earnings*` scripts),
  `main_filing_agent.py` (`filings-agent`). Keep entry points thin and put logic in packages.
- **Two pipelines:**
  - XBRL statements: `core/`, `filings_agent/`, `normalization/`.
  - Earnings text extraction: `earnings_agents/`.
  - Code both pipelines share belongs in `shared/`, `utilities/`, `db/` and `api/`.
    Don't import one pipeline from the other.
- **The SEC verification gate is mandatory for XBRL values.** A new XBRL statement value is
  written only if it has a matching visible inline-XBRL fact (`shared/sec_html_sign.py`).
  Never bypass or weaken this gate, including for derived Q4 values, deaccumulated values
  and companyfacts gap fills. The earnings extractor does not use this gate. Don't add it
  there without a decision in `docs/refactor/decisions.md`.
- **Writes are non-destructive by default.** `--upsert` only updates or fills values.
  `--replace` is the only hard replace, and it runs only after every incoming value passes
  verification. Keep this behavior.
- **`normalization/` is a separate package** (`data-normalization-service`, installed
  editable). Change its public API deliberately and run its tests too.
- **Persistence layers:** `db/`, `database/` and `data_access/` overlap. Put new code in the
  layer the module already uses.
  TODO: pick the canonical layer and record the choice in `docs/refactor/decisions.md`.
- **Secrets** live in `.env` (template: `env.example`). Never commit `.env` or credentials.
- **Tests stay offline by default.** Anything that needs network, Mongo or Redis is marked
  with `requires_network` or `requires_database` (see `pytest.ini`).

## Commands

```bash
make setup            # once per clone: locked deps + Chromium shell + git hooks
make check            # THE gate: format-check, lint, typecheck, test, test-integration,
                      # test-e2e, security (everything except evals)
make test             # hermetic suite (tests/ + normalization/tests), parallel, + coverage floor
make test-unit        # same without coverage (what the pre-push hook runs)
make test-integration | test-e2e | eval | eval-live | golden | coverage | quarantine
make format           # ruff format, files changed on this branch
make help             # everything else
```

Git hooks run automatically: **on commit** format, lint and secret scan (staged
files); **on push** typecheck and unit tests. There is no hosted CI; `make check`
is the full gate. Details and the "ratchet" baselines: [CONTRIBUTING.md](CONTRIBUTING.md).
Tests are hermetic by default (no network, no real LLM, no developer `.env`):
see `tests/README.md`.

## Definition of done

A change is done only when all of these hold:

1. **`make check` passes before any commit or push.** (Until it exists, run the minimum
   gate above.)
2. **Every change includes tests.** A bug fix includes a regression test that fails without
   the fix.
3. **A refactor commit doesn't change behavior.** Keep refactors and behavior changes in
   separate commits.
4. **Never skip hooks or CI** (no `--no-verify`, no disabled workflows). **Never lower the
   coverage floor** (`tests/coverage_floor.json`, checked by `make test`). Never delete,
   skip or weaken a failing test to go green; quarantine it (`tests/quarantine.txt`) with a
   `known-bugs.md` entry. Never add to a quality baseline (`ruff-baseline.toml`,
   `.basedpyright/baseline.json`, `tools/quality/audit-allowlist.txt`) to get a change through.
5. **Only one agent edits a given file at a time.** Work on your own branch or git worktree.
   Never commit straight to `main`.
6. **Session protocol:** at the start of every session, read `docs/refactor/progress.md`,
   `docs/refactor/decisions.md` and `docs/refactor/known-bugs.md`. At the end, update
   `progress.md` (what changed, what's next) and `decisions.md` (any decision made, with
   its reason). Add bugs you find but don't fix to `known-bugs.md`.

## Enforcement

These rules are enforced by tool-neutral mechanisms, never only by hooks built into one AI
tool. Enforced by the `Makefile` (`make check`) and version-controlled git hooks
(`.pre-commit-config.yaml`, installed by `make setup`). There is no hosted CI by
choice (no paid GitHub Actions); hooks + `make check` are the gate.
