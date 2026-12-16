# application/ — use cases, pipelines, agents, ports

Root rules: [AGENTS.md](../../../AGENTS.md). This file adds the rules for this layer.

**What belongs here:** one folder per use case: `xbrl_ingest/`, `filings/`, `earnings/`,
`normalization/`, `guidance/`, `company_profile/`, `reporting/`. Inside a use case:
`pipeline.py` (the ordered steps), `state.py`, `steps/` (one `*Step` per file), `agents/`
(an agent = prompt sections + tool set + loop policy), `tools/` (tools only this use case
needs).

**`ports.py`** declares every outside dependency as a `typing.Protocol`, named `*Repo`
(storage), `*Gateway` (external data) or `*Port` (anything else). Application code talks
to the outside only through these. Adapters live in `src/gotham/infrastructure/` and are
wired in `src/gotham/interface/composition.py`. (Today most use cases still import
`infrastructure` through `.importlinter` exemptions: review F2. New code uses a port.)

**May import:** `gotham.domain`, `gotham.harness`, `pydantic`.

**Never:** `gotham.infrastructure`, `gotham.interface`; `pymongo`, `redis`, `requests`,
`httpx`, `playwright`, Arelle; provider SDKs; environment variables; building prompt
strings by hand (declare `PromptSection`s; `harness/context` renders them).

**The two pipelines stay independent:** `filings/` and `earnings/` never import each
other. Shared logic moves down to `domain/` or `harness/`.

**The SEC gate** (`ValueVerifier` port) runs on XBRL values before they are written, to
correct their sign. It never withholds or marks a value (D-224).
