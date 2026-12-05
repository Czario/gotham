#!/usr/bin/env bash
# Print the Python files changed on this branch: committed since the merge-base
# with $BASE_REF (default origin/main), plus uncommitted and untracked files.
# Used by `make format` / `make format-check` so legacy files are formatted
# only when touched (format ratchet).
set -euo pipefail
cd "$(dirname "$0")/../.."
base="${BASE_REF:-origin/main}"
mb="$(git merge-base "$base" HEAD 2>/dev/null || true)"
{
  if [[ -n "$mb" ]]; then git diff --name-only --diff-filter=ACMR "$mb" -- '*.py'; fi
  git ls-files --others --exclude-standard -- '*.py'
} | sort -u | while read -r f; do [[ -f "$f" ]] && echo "$f"; done
