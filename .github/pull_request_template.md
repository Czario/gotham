## What and why

<!-- One or two sentences. Link the issue / known-bugs.md id / plan step. -->

## Type

- [ ] Refactor (no behavior change)
- [ ] Bug fix (includes a regression test)
- [ ] Behavior change / feature
- [ ] Tests / tooling / docs only

## Checklist

- [ ] `make check` passes locally (paste the last lines below)
- [ ] Git hooks were not bypassed (no `--no-verify`)
- [ ] Tests added or updated; bug fixes include a regression test
- [ ] Refactor and behavior changes are in separate commits
- [ ] Coverage floor not lowered; no test deleted, skipped or weakened to go green
- [ ] Golden-file changes are intended and reviewed (`make golden`)
- [ ] Baselines (`ruff-baseline.toml`, `.basedpyright/baseline.json`, `tools/quality/audit-allowlist.txt`) only shrank
- [ ] No secrets, `.env` values or personal data in the diff
- [ ] `docs/refactor/progress.md` / `decisions.md` / `known-bugs.md` updated if relevant

## `make check` output

```
<paste the tail here>
```
