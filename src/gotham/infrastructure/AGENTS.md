# infrastructure/ — adapters for the outside world

Root rules: [AGENTS.md](../../../AGENTS.md). This file adds the rules for this layer.

**What belongs here:** implementations of the ports in `application/ports.py` and of the
ADK interfaces the harness uses:

| Folder | Owns |
|---|---|
| `config/` | the one typed `Settings` (env-only); **the only place besides `interface/` that reads environment variables** |
| `llm/` | ADK `BaseLlm` adapters (Gemini, Claude, LiteLlm for DeepSeek/Groq/Ollama/OpenAI), dev cache, rate limits; **the only place that imports provider SDKs** |
| `sec/` | one SEC HTTP client (User-Agent, shared rate limiter, retry), submissions, EDGAR, URL and ticker resolution |
| `xbrl/` | Arelle parsing and statement extraction |
| `verification/` | the SEC inline-XBRL verification gate and its browser pool |
| `documents/` | HTML/PDF fetching (URL allowlist, size and time caps) and parsing |
| `storage/` | `mongo/`, `redis/`, `files/` repositories, queue, progress, locks |
| `observability/` | logging bootstrap, run logs, audit and usage sinks |

**May import:** `gotham.domain`, `gotham.harness`, `gotham.application` (ports and their
types), any third-party library.

**Never:** `gotham.interface`; business decisions (what to write, when to retry, what a
value means) — those live in `domain/` or `application/`. Adapters translate, they don't
decide.

**Each adapter has an integration test** against the real service (Docker) or a faithful
fake (`tests/integration`). Credentials come from `Settings` as `SecretStr` and are never
logged.
