#!/usr/bin/env bash
# Dependency audit of the LOCKED environment (uv.lock), all groups.
# Advisories listed in tools/quality/audit-allowlist.txt are tolerated (legacy);
# anything new fails.  Usage: tools/quality/audit.sh
set -euo pipefail
cd "$(dirname "$0")/../.."
req="$(mktemp)"; trap 'rm -f "$req"' EXIT
uv export --frozen --format requirements-txt --no-hashes --no-emit-project \
  --no-emit-local --all-groups -o "$req" >/dev/null
ignores=()
while read -r id _; do
  [[ -z "$id" || "$id" == \#* ]] && continue
  ignores+=(--ignore-vuln "$id")
done < tools/quality/audit-allowlist.txt
exec uvx "pip-audit@${PIP_AUDIT_VERSION:-2.9.0}" --disable-pip --no-deps --progress-spinner off \
  -r "$req" "${ignores[@]}"
