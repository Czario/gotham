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

The codebase is moving into one layered package, `src/gotham/`, on **Google ADK** (plan:
`docs/refactor/02-plan.md`, decisions D-14, D-15). Until each file has moved, the legacy
top-level packages still run; the section "Legacy code" below applies to them.

### Layers (`src/gotham/`)

| Layer | Holds | May import |
|---|---|---|
| `interface/` | CLIs, workers, scripts, `composition.py` (the composition root) | every layer |
| `infrastructure/` | adapters: `Settings`, LLM providers (ADK `BaseLlm`), SEC/HTTP, XBRL, the verification gate, Mongo/Redis/files, logging | application, harness, domain |
| `application/` | use cases (`filings/`, `earnings/`, `normalization/`, ...): pipelines, steps, agents, `ports.py` | harness, domain |
| `harness/` | the generic agent runtime on Google ADK: models registry, tools, context, loop, orchestration, tracing | domain, `google.adk`, `google.genai.types` |
| `domain/` | pure rules: forms, periods, concepts, statements, validation, earnings math, typed errors | the standard library and `pydantic` only |

Each layer folder has an `AGENTS.md` with its detailed rules. Read it before you add code
there. The hard rules:

- **Imports only point down** the table. Application code reaches databases, HTTP and
  models **only through the Protocols in `application/ports.py`**; adapters implement them.
- **Provider SDKs** (`litellm`, `openai`, `anthropic`, model calls through `google.genai`) are
  imported only in `infrastructure/llm/`.
- **Prompts are built only in `harness/context/`.** Agents declare prompt sections; no
  `SystemMessage(...)`, `LlmAgent(instruction=...)` or `{"role": "system"}` elsewhere.
- **Environment variables** are read only in `infrastructure/config/` and `interface/`.
- **The two pipelines** (`application/filings`, `application/earnings`) never import each
  other. Shared logic moves down to `domain/` or `harness/`.
- **Enforced** by `make lint-imports` (part of `make check` and the pre-push hook):
  import-linter contracts in `.importlinter` plus AST rules in `tests/architecture/`. Their
  exception lists (`ignore_imports`, `TEMPORARY_EXCEPTIONS`) are ratchets: only a Stage 3
  move may add an entry, for a violation the moved code already had, and Stage 7 requires
  them to be empty.

### Naming and where new code goes

- Modules and packages: `snake_case`, named for what they hold (`periods/fiscal.py`, not
  `utils.py` or `helpers.py`). No new `utilities/`, `shared/`, `common/` or `misc/` folders.
- Classes: storage ports and adapters `*Repo`, external data `*Gateway`, other ports
  `*Port`, pipeline steps `*Step`, agents `*Agent`, errors `*Error` (subclass of
  `domain.errors.GothamError`).
- New code goes into `src/gotham/` in the layer the table above gives it, never into a
  legacy package. To change legacy code that has not moved yet, change it in place.
- **Moved code keeps working at its old path** through an identity alias until step S3.17;
  don't add new imports of the old path. Move files only with `make move` (it carries the
  lint, type and coverage ratchets along).

### Product rules (all code)

- **The SEC verification gate is mandatory for XBRL values.** A new XBRL statement value is
  written only if it has a matching visible inline-XBRL fact (today `shared/sec_html_sign.py`;
  later `infrastructure/verification/`). Never bypass or weaken this gate, including for
  derived Q4 values, deaccumulated values and companyfacts gap fills. The earnings extractor
  does not use this gate. Don't add it there without a decision in
  `docs/refactor/decisions.md`.
- **Writes are non-destructive by default.** `--upsert` only updates or fills values.
  `--replace` is the only hard replace, and it runs only after every incoming value passes
  verification. Keep this behavior.
- **Secrets** live in `.env` (template: `env.example`). Never commit `.env` or credentials.
- **Tests stay offline by default.** Anything that needs network, Mongo or Redis is marked
  with `requires_network` or `requires_database` (see `pytest.ini`).

### Legacy code (until it moves)

- Entry points: `sec_scraper_cli.py` (`uv run main`), `worker_10kq.py`
  (`sec-scraper-worker`), `earnings_agents/cli/` (`earnings*` scripts),
  `main_filing_agent.py` (`filings-agent`). Console script names never change.
- XBRL pipeline: `core/`, `filings_agent/`, `normalization/`; earnings pipeline:
  `earnings_agents/`; shared code: `shared/`, `utilities/`, `db/`, `api/`. Don't add new
  imports from one pipeline into the other.
- `normalization/` is still installed as a separate package (`data-normalization-service`)
  until step S3.11 folds it in. Run its tests too when you change it.
- Persistence: `db/`, `database/` and `data_access/` overlap; the target is
  `infrastructure/storage/`. Until then, put new code in the layer the module already uses.

## Commands

```bash
make setup            # once per clone: locked deps + Chromium shell + git hooks
make check            # THE gate: format-check, lint, lint-imports, typecheck, test,
                      # test-integration, test-e2e, security (everything except evals)
make test             # hermetic suite (tests/ + normalization/tests), parallel, + coverage floor
make test-unit        # same without coverage (what the pre-push hook runs)
make test-integration | test-e2e | eval | eval-live | golden | coverage | quarantine
make format           # ruff format, files changed on this branch
make lint-imports     # layer boundaries of src/gotham (import-linter + AST rules)
make help             # everything else
```

Git hooks run automatically: **on commit** format, lint and secret scan (staged
files); **on push** layer boundaries, typecheck and unit tests. There is no hosted CI; `make check`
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
