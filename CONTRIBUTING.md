# Contributing

For humans and AI agents alike. The working rules are in [AGENTS.md](AGENTS.md);
this file covers the quality gates and how to use them.

## One-time setup

Prerequisites: [uv](https://docs.astral.sh/uv/), git, and (optionally) Docker for
the integration tests.

```bash
make setup
```

This installs the locked environment, the Chromium headless shell used by a few
tests, and the **git hooks** (`.git/hooks/pre-commit` and `pre-push`, managed by
[pre-commit](https://pre-commit.com) from `.pre-commit-config.yaml`). Run it
again after cloning or after `.pre-commit-config.yaml` changes. The first run
also downloads gitleaks (no Go install needed).

## What runs automatically

There is no hosted CI. The checks run on your machine, through the hooks:

| When | Hook | What it checks | Time |
|---|---|---|---|
| `git commit` | pre-commit | merge-conflict markers, big files, YAML/TOML/JSON syntax, private keys, **secrets** (gitleaks on the staged diff), **format** (ruff, staged `.py` files), **lint** (ruff, staged `.py` files) | seconds |
| `git push` | pre-push | **layer boundaries** (`make lint-imports`), **typecheck** (basedpyright), **tests** (`make test-unit`: the hermetic suite, in parallel) | ~1 min |

The format hook **rewrites** staged files. When it does, the commit stops so you
can review the change: `git add` the files and commit again.

**Never bypass hooks** (`--no-verify`, `SKIP=...`): AGENTS.md rule 4. If a hook is
wrong, fix the hook in a reviewed commit.

## The full gate: `make check`

Run it before you push anything significant, and always before merging:

```
make check  =  format-check  lint  lint-imports  typecheck  test  test-integration  test-e2e  security
```

| Target | What | Notes |
|---|---|---|
| `make format` / `format-check` | ruff format | only Python files changed on your branch (vs `origin/main`) |
| `make lint` | ruff (pyflakes, pycodestyle errors, bugbear) | whole repo, baseline-aware |
| `make lint-imports` | layer boundaries of `src/gotham`: import-linter (`.importlinter`) + AST rules (`tests/architecture`) | see AGENTS.md "Layers" |
| `make typecheck` | basedpyright, standard mode | whole repo, baseline-aware |
| `make test` | hermetic suite + **coverage floor** | no network, no real LLM, no `.env`; see `tests/README.md` |
| `make test-integration` | `tests/integration` | needs Docker running; `make check NO_DOCKER=1` skips the container tests **explicitly** |
| `make test-e2e` | `tests/e2e` smoke flows | |
| `make security` | pip-audit (locked deps), Semgrep (new findings only), gitleaks (branch commits) | needs network |
| `make eval` | golden-task evals (replay) | **not** part of `check`; `make eval-live` uses real keys and costs money |

`make help` lists every target.

## Ratchets: how legacy code is gated

The codebase predates these gates. Instead of failing on thousands of legacy
issues, each gate freezes today's state and **fails on anything new**. Each
frozen list may only shrink.

| Gate | Frozen state | When you fix legacy issues |
|---|---|---|
| Lint | `ruff-baseline.toml` (file → rules it may still violate) | `make lint-baseline-prune` |
| Types | `.basedpyright/baseline.json` | `make typecheck-baseline-prune` |
| Format | legacy files are formatted when you first touch them | (optional) one `make format-all` commit; add its hash to `.git-blame-ignore-revs` |
| Coverage | `tests/coverage_floor.json` (per file + total) | `make coverage-floor-update` (only raises; also records deleted files) |
| Dependencies | `tools/quality/audit-allowlist.txt` (known advisories) | delete the line after upgrading |
| SAST | Semgrep only reports findings new relative to `origin/main` | |
| Layers | `ignore_imports` in `.importlinter`, `TEMPORARY_EXCEPTIONS` in `tests/architecture/test_layer_rules.py` | delete the entry; a stale entry fails the test |

**Moving a file** (refactor Stage 3): use `make move ARGS="old.py src/gotham/...py"`
(`tools/quality/move.py`). It does `git mv`, leaves an alias stub at the old path, and
re-keys the file's entries in all three path-keyed ratchets (ruff, basedpyright,
coverage), so a move never looks like new violations or lost coverage.

Never add entries to a baseline by hand to get a change through. If you must
accept a new exception, add it to the hand-written section (`ruff.toml`
`extend-per-file-ignores`, or a reviewed allowlist line) with a reason, and
record it in `docs/refactor/decisions.md`.

Formatting note: touching a legacy file reformats the whole file, which adds
noise to the diff. Keep such reformat-only changes in their own commit when you
can.

## Pull requests

Use the PR template checklist (`.github/pull_request_template.md`) and paste
the tail of `make check`. Dependabot opens grouped dependency PRs monthly. Run
`make check` on those too before merging.

## Tests

Layout, markers, fakes, golden files, quarantine and the coverage floor are
described in [tests/README.md](tests/README.md).
