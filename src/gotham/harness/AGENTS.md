# harness/ — the generic agent runtime (Google ADK)

Root rules: [AGENTS.md](../../../AGENTS.md). This file adds the rules for this layer.

**What belongs here:** everything an agent needs that does not know about filings or
earnings:

| Folder | Owns |
|---|---|
| `models/` | model registry: role → `ModelSpec` (provider, model id, capabilities) |
| `tools/` | tool registry, argument schema validation, permissions (`read` / `write` / `destructive`), result caps, sandbox (calculator, bounded search, path jail), shared document tools |
| `context/` | **the only place that builds model-facing prompts**: prompt sections, assembly, token budget, compaction, untrusted-content labelling, memory port |
| `loop/` | ADK `LlmAgent` construction + loop policies (finalize/validator, nudge, non-resolving turns, repeat detection, step cap), `parse_llm_json` |
| `orchestration/` | steps, sequential pipeline with early exit, background steps, deadlines, typed retry policy |
| `tracing/` | events, usage records (tokens, cost, latency), transcripts, hooks |

**May import:** `gotham.domain`, `google.adk`, `google.genai.types`, `pydantic`.

**Never:** `gotham.application`, `gotham.infrastructure`, `gotham.interface`; provider SDKs
(`litellm`, `openai`, `anthropic`, model calls through `google.genai`); Mongo/Redis/HTTP
clients; environment variables. Model and storage access come in through ADK interfaces
(`BaseLlm`, session/memory services) that `infrastructure/` implements.

**Behavior changes here are high risk.** Every change runs the loop contract suite
(`tests/harness`), the prompt goldens and `make eval`, and a refactor step that touches
the loop, context or providers is a STOP point (docs/refactor/02-plan.md).
