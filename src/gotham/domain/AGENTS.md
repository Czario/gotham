# domain/ — pure business rules

Root rules: [AGENTS.md](../../../AGENTS.md). This file adds the rules for this layer.

**What belongs here:** forms and statement constants, periods and fiscal math, concepts
and hierarchy identity, statement models, filing validation rules, the persist decision
policy, earnings math (scale, currency, deaccumulation, derived values), typed errors
(`errors.py`).

**May import:** the Python standard library, `pydantic`, `dateutil`, and other `gotham.domain`
modules. Nothing else from gotham.

**Never:** I/O of any kind (Mongo, Redis, HTTP, files, browser, Arelle), LLM or agent
frameworks (`google.*`, `litellm`, `langchain*`), environment variables, logging setup,
global mutable state. A function that needs data receives it as an argument.

**Tests:** plain unit tests with literal inputs; no fixtures that touch services.
If moved code turns out to do I/O, it belongs in `application/` (behind a port) instead.
