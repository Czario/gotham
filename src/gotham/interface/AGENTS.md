# interface/ — CLIs, workers, scripts, composition root

Root rules: [AGENTS.md](../../../AGENTS.md). This file adds the rules for this layer.

**What belongs here:** entry points only: `cli/` (one module per console script),
`workers/` (Redis queue workers), `scripts/` (one-off maintenance scripts), and
`composition.py`, the **composition root** that loads `Settings`, configures logging once,
builds the adapters and hands them to the application.

**May import:** every gotham layer and any library.

**Keep it thin:** parse arguments, build the objects, call one application function,
print or publish the result. No business logic, no queries, no prompt text. If a CLI
function grows past argument handling and output formatting, move the logic down.

**Console script names never change** (`main`, `load-statement`, `sec-scraper-worker`,
`filings-agent`, `earnings*`): they are the public interface, pinned by the CLI `--help`
goldens in `tests/characterization`.

**Destructive operations** (`--replace`, hierarchy repair, promotions) require an explicit
flag and are never the default.
