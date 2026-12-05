# Quality gates.  `make setup` once, then `make check` before every push.
# Git hooks (installed by `make setup`) run the fast gates automatically:
#   on commit: format + lint + secret scan (staged files)
#   on push:   typecheck + fast unit tests
# There is no hosted CI; `make check` is the full gate.  See CONTRIBUTING.md.
#
# Legacy code is gated by RATCHETS, not by a big-bang cleanup:
#   lint      ruff, per-file baseline (ruff-baseline.toml) — may only shrink
#   imports   layer boundaries of src/gotham (.importlinter + tests/architecture)
#   format    ruff format, enforced on files changed on this branch
#   typecheck basedpyright, baseline (.basedpyright/baseline.json) — may only shrink
#   coverage  per-file floors + total (tests/coverage_floor.json) — may only rise
#   security  dependency advisories allowlist; Semgrep reports NEW findings only

SHELL      := bash
PYTEST     := uv run --frozen pytest -p no:cacheprovider
LINT_IMPORTS := uv run --frozen lint-imports --no-cache
HERMETIC   := not eval and not live and not requires_docker
PARALLEL   := -n auto   # pytest-xdist: the suite is I/O-bound, ~3x faster
CHANGED_PY  = $(shell tools/quality/changed_py.sh)
SEMGREP    := uvx semgrep@1.188.0
BASE_REF   ?= origin/main
export BASE_REF

.DEFAULT_GOAL := help
.PHONY: help setup format format-all format-check lint lint-imports lint-baseline-prune typecheck \
        typecheck-baseline-prune test test-unit test-fast test-integration test-e2e eval eval-live golden coverage coverage-floor-update quarantine move \
        security security-deps security-sast security-secrets check

help: ## List targets
	@grep -E '^[a-z0-9-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-26s %s\n", $$1, $$2}'

# ── setup ────────────────────────────────────────────────────────────────────
setup: ## Install deps + git hooks (pre-commit, pre-push). Run once per clone.
	uv sync --frozen
	uv run --frozen pre-commit install --install-hooks
	uv run --frozen playwright install --only-shell chromium
	@echo "setup done: hooks installed (.git/hooks/pre-commit, pre-push)"

# ── format / lint / typecheck ────────────────────────────────────────────────
format: ## Format Python files changed on this branch (vs origin/main)
	@files="$(CHANGED_PY)"; if [ -n "$$files" ]; then uv run --frozen ruff format --force-exclude $$files; else echo "format: no changed Python files"; fi

format-all: ## One-off: format the whole repo (do it in its own commit; see CONTRIBUTING)
	uv run --frozen ruff format .

format-check: ## Fail if a changed Python file is not formatted
	@files="$(CHANGED_PY)"; if [ -n "$$files" ]; then uv run --frozen ruff format --check --force-exclude $$files; else echo "format-check: no changed Python files"; fi

lint: ## Ruff lint (baseline-aware: new violations fail)
	uv run --frozen ruff check .

lint-imports: ## Layer boundaries of src/gotham (.importlinter) + AST layer rules (tests/architecture)
	$(LINT_IMPORTS)
	$(PYTEST) tests/architecture -q

lint-baseline-prune: ## Shrink ruff-baseline.toml after fixing legacy violations
	uv run --frozen python tools/quality/ruff_baseline.py --prune

typecheck: ## basedpyright (baseline-aware: new errors fail)
	uv run --frozen basedpyright

typecheck-baseline-prune: ## Shrink the type baseline after fixing legacy errors
	uv run --frozen basedpyright --writebaseline

# ── tests ────────────────────────────────────────────────────────────────────
test: ## Hermetic suite (unit, characterization, harness, fake-backed integration/e2e) + coverage floor
	$(PYTEST) $(PARALLEL) -m "$(HERMETIC)" --cov --cov-report=term:skip-covered --cov-report=xml --cov-report=html
	uv run --frozen python -m tests.support.coverage_floor

test-unit: ## Hermetic suite without coverage (pre-push hook)
	$(PYTEST) $(PARALLEL) -m "$(HERMETIC)" -q

test-fast: ## Quick inner loop: hermetic, excluding slow tests
	$(PYTEST) $(PARALLEL) -m "$(HERMETIC) and not slow" -q -x

test-integration: ## tests/integration: fakes + Docker containers (Mongo 7, Redis 7). NO_DOCKER=1 to skip containers explicitly
	@if [ "$(NO_DOCKER)" != 1 ] && [ -z "$$TEST_MONGODB_URI" ] && ! docker info >/dev/null 2>&1; then \
	  echo "test-integration: Docker is not running, so the real Mongo/Redis tests cannot run."; \
	  echo "  Start Docker, or run 'make check NO_DOCKER=1' to skip them explicitly."; exit 1; fi
	$(PYTEST) tests/integration

test-e2e: ## E2E smoke flows on the host
	$(PYTEST) tests/e2e

eval: ## Golden-task evals, replay mode (offline, deterministic). Not part of check.
	$(PYTEST) -m eval tests/evals

eval-live: ## Evals against the real provider (uses .env keys; costs money; non-deterministic)
	GOTHAM_TEST_USE_DOTENV=1 GOTHAM_EVAL_LIVE=1 $(PYTEST) -m eval tests/evals

golden: ## Accept INTENDED golden-file changes; review the diff before committing
	$(PYTEST) tests/characterization tests/harness tests/integration tests/e2e --update-golden

coverage: ## Per-package coverage report (riskiest first) from the last `make test`
	uv run --frozen python -m tests.support.coverage_floor

coverage-floor-update: ## Raise the coverage floor to current numbers (never lowers it)
	uv run --frozen python -m tests.support.coverage_floor --update

move: ## Move modules into src/gotham with their ratchets: make move ARGS="old.py src/gotham/x.py ..."
	uv run --frozen python tools/quality/move.py $(ARGS)

quarantine: ## List quarantined tests
	@grep -v '^#' tests/quarantine.txt | grep -v '^$$'

# ── security ─────────────────────────────────────────────────────────────────
security: security-deps security-sast security-secrets ## Dependency audit + SAST + secret scan

security-deps: ## pip-audit of uv.lock (new advisories fail; see tools/quality/audit-allowlist.txt)
	tools/quality/audit.sh

security-sast: ## Semgrep: findings NEW relative to $(BASE_REF) fail
	$(SEMGREP) scan --config p/python --metrics=off --quiet --error \
	  --baseline-commit "$$(git merge-base $(BASE_REF) HEAD)" .

security-secrets: ## gitleaks over every commit on this branch (staged diff is scanned on commit)
	uv run --frozen pre-commit run gitleaks-branch --hook-stage manual --all-files

# ── the gate ─────────────────────────────────────────────────────────────────
check: format-check lint lint-imports typecheck test test-integration test-e2e security ## Everything except eval
	@echo "make check: OK"
