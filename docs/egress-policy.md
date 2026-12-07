# Data egress policy

What data leaves this system, where it goes, and the rules the code enforces.
Written for SEC-5 (decisions D-100). Change this file together with any code
that adds a destination.

## What we handle

Public company disclosures only: SEC filings (XBRL, HTML), press releases and
exhibits, and company investor-relations documents. The system holds no
end-user personal data. The sensitive values it holds are credentials: LLM
provider API keys, the Mongo/Redis connection strings, and the SEC User-Agent
contact.

## Destinations

| Destination | What is sent | When | Control |
|---|---|---|---|
| LLM provider: DeepSeek (default), Groq or Gemini (hosted) | prompts: instructions, filing/press-release text, tool results, extracted values | every agent run | `LLM_PROVIDER`; key from env only (`Settings`, `SecretStr`) |
| Ollama (local) | the same prompts, to a model on your own host | when `LLM_PROVIDER=ollama` | `OLLAMA_BASE_URL`; nothing leaves your network |
| SEC EDGAR (sec.gov) | HTTP requests for filings and company data, with the SEC User-Agent contact | every filing run | shared SEC rate limiter; `SEC_USER_AGENT` |
| Company IR sites (public https) | HTTP GET of press releases / exhibits | earnings runs with a URL | `url_policy`: https and public addresses only, every redirect checked, size cap; optional host allow list `DOCUMENT_FETCH_ALLOWED_HOSTS` (SEC-2, D-72) |
| MongoDB, Redis | extracted values, run records, usage and transcripts (OBS-1/2/3), job queue, progress messages | always | your own infrastructure (`MONGODB_URI`, `REDIS_URL`) |

Filing text is public, so sending it to a hosted LLM provider is permitted.
Choose `LLM_PROVIDER=ollama` when prompts must stay on your own hosts.

## Rules the code enforces

- **Keys come from the environment only.** They are read once into `Settings`
  as `SecretStr`, never written to files, and never put in prompts or URLs we build.
- **Secrets are masked in everything that leaves a process.**
  `gotham.harness.tracing.redaction` masks every registered key, plus the
  usual key, token and Authorization shapes. This covers:
  - log records, including tracebacks (installed by the logging bootstrap);
  - provider error details, which both agent loops redact before they are
    logged, published to Redis progress, or raised into job errors and run
    records.
- **Only provider adapters call model APIs** (`infrastructure/llm/`), so every
  prompt goes to a provider chosen through `Settings`.
- **Document fetches follow one URL policy** (SEC-2). Model-supplied search
  patterns are bounded (SEC-4).

## Local stores that hold prompt text

- `.llm_cache/` is the dev-only LLM response cache, off unless `LLM_CACHE=1`.
  It stores full prompts, including filing text, on the local disk. It is
  git-ignored. Do not enable it on shared or production hosts.
- `agent_transcripts` (Mongo, OBS-2) stores full prompts, replies and tool
  results for replay. Keep the database private and set retention to match
  your policy.
- `traces.jsonl` (`OTEL_TRACES_FILE`, OBS-5) exists only when
  `OTEL_TRACING=1`. ADK's model-call spans include the full request and
  response by default, so prompt text is stored there too. Set
  `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false` to keep only timings, token
  counts and identifiers.

## Deployment (TODO, cloud vendor not chosen)

- Keep keys in the platform's secret manager and inject them as environment
  variables.
- Restrict egress to the destinations above: the chosen LLM provider,
  `*.sec.gov`, the allowed IR hosts, and your Mongo and Redis.
- Tracing: replace the local traces file with an OTLP exporter to the chosen
  backend (it becomes a destination in the table above).
