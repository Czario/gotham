# Tests

Framework: **pytest** (config in `pytest.ini`, coverage config in `pyproject.toml`).
Run everything with `make test`; see `make help` for the other targets.

## Layout

| Folder | Marker (auto) | What goes here |
|---|---|---|
| `tests/unit/`, `normalization/tests/` | `unit` | Fast, isolated tests (pre-existing suites). |
| `tests/characterization/` | `characterization` | Pins CURRENT behavior, right or wrong: CLI `--help`, public API signatures, form/period tables, known-bug behavior. |
| `tests/harness/` | `harness` | Agent loops (both forks), tools, context assembly with golden prompt snapshots. |
| `tests/architecture/` | `architecture` | Layer rules of `src/gotham` that import-linter cannot express (provider SDKs, env reads, prompt building). Run by `make lint-imports`. |
| `tests/integration/` | `integration` | Fakes (fakeredis, mongomock, FakeHttp) and Docker containers (Mongo 7, Redis 7). |
| `tests/e2e/` | `e2e` | 3 smoke flows: XBRL filing graph, earnings worker, XBRL queue worker. |
| `tests/evals/` | `eval` | Golden tasks + transcripts. **Excluded from `make test`**; run `make eval` / `make eval-live`. |
| `tests/support/` | | Shared harness: fake LLM, record/replay, goldens, guards, fakes, pytest plugin, coverage floor. |
| `tests/golden/` | | Golden files (snapshots). |
| `tests/cassettes/` | | Recorded LLM interactions for replay. |

Naming: `test_<behavior>.py`, `test_<what>_<expected outcome>()`. A test for a
known bug is named `test_kb<N>_*` and refers to `docs/refactor/known-bugs.md`.

## Hermetic by default (`tests/support/plugin.py`, loaded for every run)

* **Environment**: project env vars (`MONGODB_*`, `*_API_KEY`, `LLM_*`, …) are
  removed and replaced by a fixed test env. `load_dotenv()` is a no-op, so a
  developer `.env` is never read. Opt out with `GOTHAM_TEST_USE_DOTENV=1` (live
  evals only).
* **Network**: sockets to non-loopback hosts raise `NetworkBlocked`.
* **LLM providers**: OpenAI-compatible, Ollama and Gemini SDK calls raise
  `RealProviderCallBlocked`.
* Opt out per test with `@pytest.mark.requires_network` or `@pytest.mark.live`.

## Fakes and fixtures

* `ScriptedChatModel` (`tests/support/fake_llm.py`): a deterministic chat model.
  The script items are `AIMessage`s (use the `text()`, `tool_call()`,
  `finalize()`, `invalid_tool_call()` builders), exceptions to raise, or
  callables. It records every call (`.calls[i].messages`, `.tool_names`).
  Install it with the `scripted_llm` fixture or `install_chat_llm(monkeypatch, model)`.
  The E2E `router` fixture answers whichever finalize tool an agent binds.
* **Record/replay** (`tests/support/replay.py`): `ReplayChatModel("name")`
  replays `tests/cassettes/name.json`. A missing interaction raises
  `CassetteMiss`; requests are keyed by content, not by tool-call ids. Record
  with `GOTHAM_LLM_RECORD=1` and a real model (needs network, so use a `live` test).
* Fixtures: `mongo` (mongomock), `fake_redis`, `fake_http` (route `requests`
  calls to canned responses; unmatched calls fail), `real_mongo`/`real_redis`
  (Docker; skip without Docker; or set `TEST_MONGODB_URI` / `TEST_REDIS_URL`).

## Golden files

`assert_golden(name, text)` / `assert_golden_json(name, data)` compare with
`tests/golden/<name>`. A missing golden is written and the test fails once.
After an **intended** change, run `make golden` and review the diff like code.

## Quarantine (flaky or known-broken tests)

Add a line to `tests/quarantine.txt`: `<node id or prefix> | KB-<n> | reason`.
The test becomes a strict xfail: if it starts passing, the run fails, so the
quarantine line must be removed. Every quarantine needs a `known-bugs.md` entry.
Never delete or weaken a failing test to make the suite green.

## Coverage floor

`make test` writes `.coverage` and runs `tests/support/coverage_floor.py`,
which fails if the total or any source FILE drops below `tests/coverage_floor.json`
(the per-package table is a report only). A floored file that disappears fails the
check: moves go through `make move` (re-keys the floor), deliberate deletions are
recorded with `make coverage-floor-update`.
After raising coverage, run `make coverage-floor-update` (it only ever raises
floors). Lowering a floor needs a hand edit and a `decisions.md` entry.

## Evals

`tests/evals/tasks/*.json` hold the agent input, the expected answer and a
golden model transcript. Replay mode drives the harness with the transcript
(deterministic). Live mode (`make eval-live`) asks the real provider and is
scored per field. Reports go to `.eval-results/<mode>.json`.
