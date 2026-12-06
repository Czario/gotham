"""Eval runner: golden tasks for agent behavior, scored per field.

A task (``tasks/*.json``) holds the agent input, the expected answer and a
golden *transcript* (the model turns a good model produced).

* replay mode (default): the transcript drives a ScriptedChatModel, so the run is
  deterministic and checks the harness around the model (parsing, validation,
  business rules, retries) and that the transcript still fits the tools.
* live mode (``GOTHAM_EVAL_LIVE=1``): the real configured provider answers;
  scores measure the model+prompt.  Non-deterministic; never in ``make test``.

Results are written to ``.eval-results/<mode>.json`` (git-ignored).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from gotham.harness.models.messages import AIMessage

TASK_DIR = Path(__file__).parent / "tasks"
RESULTS_DIR = Path(__file__).resolve().parents[2] / ".eval-results"


@dataclass
class EvalResult:
    task_id: str
    mode: str
    passed: bool
    score: float
    fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    error: str | None = None
    model_calls: int = 0
    seconds: float = 0.0


def load_tasks() -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(TASK_DIR.glob("*.json"))]


def live_mode() -> bool:
    return os.getenv("GOTHAM_EVAL_LIVE") == "1"


def _turn(t: dict) -> AIMessage:
    calls = [
        {"name": c["name"], "args": c.get("args", {}), "id": f"g{i}"}
        for i, c in enumerate(t.get("tool_calls", []))
    ]
    return AIMessage(content=t.get("content", ""), tool_calls=calls)


def _score(expected: dict, actual: dict | None) -> tuple[float, dict]:
    fields = {}
    for key, want in expected.items():
        got = None if actual is None else actual.get(key)
        if hasattr(got, "isoformat"):
            got = got.isoformat()
        fields[key] = {"expected": want, "actual": got, "ok": got == want}
    score = sum(f["ok"] for f in fields.values()) / max(1, len(fields))
    return score, fields


# ── agent adapters ───────────────────────────────────────────────────────────


def _run_earnings_period(task: dict, model: Any) -> tuple[dict | None, int]:
    from gotham.harness.loop import earnings_loop as ea_loop
    from gotham.application.earnings.agents import period

    calls = {"n": 0}
    original = ea_loop.build_chat_llm
    if model is not None:
        ea_loop.build_chat_llm = lambda *a, **k: model
    try:
        inp = task["input"]
        result = period.run_period_detection(
            inp["raw_text"],
            ticker=inp["ticker"],
            company_name=inp.get("company_name", ""),
            fy_end_code=inp.get("fy_end_code"),
            fy_end_month=inp.get("fy_end_month"),
        )
    finally:
        ea_loop.build_chat_llm = original
    calls["n"] = getattr(model, "call_count", 0)
    return result, calls["n"]


def _run_filings_loop(task: dict, model: Any) -> tuple[dict | None, int]:
    from gotham.harness.loop.filings_loop import run_agent_loop

    inp = task["input"]
    out = run_agent_loop(
        inp["system_prompt"],
        inp["message"],
        [],
        chat_llm=model,
        finalize_validator=None,
        max_steps=inp.get("max_steps", 8),
    )
    return out, getattr(model, "call_count", 0)


ADAPTERS = {"earnings_period": _run_earnings_period, "filings_loop": _run_filings_loop}


def run_task(task: dict, *, live: bool | None = None) -> EvalResult:
    from tests.support.fake_llm import ScriptedChatModel

    live = live_mode() if live is None else live
    mode = "live" if live else "replay"
    model = (
        None
        if live
        else ScriptedChatModel(
            [_turn(t) for t in task["transcript"]],
            # the model keeps giving its last reply (e.g. a text answer nudged
            # until the step cap, HAR-4 D-85)
            repeat_last=bool(task.get("repeat_last", False)),
        )
    )
    if live and task["agent"] == "filings_loop":
        from gotham.infrastructure.llm.factory import (
            build_filings_chat_llm as build_chat_llm,
        )

        model = build_chat_llm()
    t0 = time.perf_counter()
    try:
        actual, n = ADAPTERS[task["agent"]](task, model)
        error = None
    except Exception as exc:  # noqa: BLE001 - an eval records failures
        actual, n, error = (
            None,
            getattr(model, "call_count", 0),
            f"{type(exc).__name__}: {exc}",
        )
    if task.get("expect_error"):
        ok = error is not None and task["expect_error"] in error
        return EvalResult(
            task["id"], mode, ok, float(ok), {}, error, n, time.perf_counter() - t0
        )
    score, fields = _score(task["expected"], actual)
    return EvalResult(
        task["id"],
        mode,
        score == 1.0 and error is None,
        score,
        fields,
        error,
        n,
        time.perf_counter() - t0,
    )


def write_report(results: list[EvalResult]) -> Path:
    RESULTS_DIR.mkdir(exist_ok=True)
    mode = results[0].mode if results else "replay"
    path = RESULTS_DIR / f"{mode}.json"
    summary = {
        "mode": mode,
        "passed": sum(r.passed for r in results),
        "total": len(results),
        "mean_score": round(sum(r.score for r in results) / max(1, len(results)), 3),
        "results": [asdict(r) for r in results],
    }
    path.write_text(json.dumps(summary, indent=2, default=str) + "\n")
    return path


if __name__ == "__main__":  # python -m tests.evals.runner
    rs = [run_task(t) for t in load_tasks()]
    print(write_report(rs).read_text())
