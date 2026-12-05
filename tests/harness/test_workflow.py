"""harness/orchestration/workflow.py: step workflows on ADK (C8)."""

from __future__ import annotations

import threading

import pytest

from gotham.harness.orchestration.workflow import (
    END,
    DeclaredKeys,
    ReplaceState,
    Route,
    Step,
    Workflow,
)


def _rec(calls, name, update=None):
    def fn(state):
        calls.append((name, dict(state), threading.get_ident()))
        return update(state) if update else {**state}

    return fn


def _next_or_end(nxt):
    return Route(lambda s: END if s.get("status") == "failed" else nxt, (nxt, END))


def _three(calls, updates=None, rule=None, **kw):
    updates = updates or {}
    return Workflow(
        "wf",
        [Step(n, _rec(calls, n, updates.get(n))) for n in ("a", "b", "c")],
        entry="a",
        routes={"a": _next_or_end("b"), "b": _next_or_end("c"), "c": END},
        state=rule or ReplaceState(),
        app_name="test_app",
        **kw,
    )


def test_steps_run_in_route_order_on_the_callers_thread():
    calls = []
    out = _three(calls).invoke({"x": 1})
    assert [c[0] for c in calls] == ["a", "b", "c"]
    assert {c[2] for c in calls} == {threading.get_ident()}
    assert out == {"x": 1}


def test_route_order_not_list_order():
    calls = []
    wf = Workflow(
        "wf",
        [Step("b", _rec(calls, "b")), Step("a", _rec(calls, "a"))],
        entry="a",
        routes={"a": "b", "b": END},
        state=ReplaceState(),
        app_name="t",
    )
    wf.invoke({})
    assert [c[0] for c in calls] == ["a", "b"]


def test_a_route_to_end_stops_the_run():
    calls = []
    out = _three(calls, {"a": lambda s: {"status": "failed"}}).invoke({})
    assert [c[0] for c in calls] == ["a"] and out == {"status": "failed"}


def test_replace_state_rule():
    calls = []
    shared = [1]
    out = _three(
        calls, {"a": lambda s: {"only": s["keep"]}, "b": lambda s: "not a dict"}
    ).invoke({"keep": shared, "dropped": 1})
    assert calls[1][1] == {"only": shared}
    assert calls[2][1] == {"only": shared}  # non-dict result keeps the state
    assert out == {"only": shared} and out["only"] is shared


def test_declared_keys_rule():
    calls = []
    rule = DeclaredKeys({"x", "y", "status"})
    out = _three(
        calls,
        {
            "a": lambda s: {"y": 2, "undeclared": 3},
            "b": lambda s: None,
            "c": lambda s: {},
        },
        rule=rule,
    ).invoke({"x": 1, "replace": True})
    assert calls[0][1] == {"x": 1}
    assert calls[1][1] == {"x": 1, "y": 2}
    assert out == {"x": 1, "y": 2}


def test_declared_keys_rejects_a_non_dict_update():
    calls = []
    wf = _three(calls, {"a": lambda s: 5}, rule=DeclaredKeys({"x"}))
    with pytest.raises(TypeError, match="Expected dict, got 5"):
        wf.invoke({"x": 1})


def test_exceptions_and_interrupts_propagate():
    boom = KeyError("boom")

    def fail(_s):
        raise boom

    calls = []
    with pytest.raises(KeyError) as info:
        _three(calls, {"b": fail}).invoke({})
    assert info.value is boom

    def stop(_s):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _three([], {"a": stop}).invoke({})


def test_a_route_to_a_step_that_is_not_next_is_an_error():
    calls = []
    wf = Workflow(
        "wf",
        [Step("a", _rec(calls, "a")), Step("b", _rec(calls, "b"))],
        entry="a",
        routes={"a": Route(lambda s: "a", ("b", END)), "b": END},
        state=ReplaceState(),
        app_name="t",
    )
    with pytest.raises(ValueError, match="route from 'a' chose 'a'"):
        wf.invoke({})


def test_the_routing_table_must_be_a_chain():
    with pytest.raises(ValueError, match="one next step"):
        Workflow(
            "wf",
            [Step("a", dict), Step("b", dict), Step("c", dict)],
            entry="a",
            routes={"a": Route(lambda s: "b", ("b", "c")), "b": END, "c": END},
            state=ReplaceState(),
            app_name="t",
        )
    with pytest.raises(ValueError, match="unknown step 'z'"):
        Workflow(
            "wf",
            [Step("a", dict)],
            entry="a",
            routes={"a": "z"},
            state=ReplaceState(),
            app_name="t",
        )


def test_graph_view_lists_steps_and_every_possible_edge():
    g = _three([]).get_graph()
    assert list(g.nodes) == ["__start__", "__end__", "a", "b", "c"]
    assert [(e.source, e.target) for e in g.edges] == [
        ("__start__", "a"),
        ("a", "b"),
        ("a", END),
        ("b", "c"),
        ("b", END),
        ("c", END),
    ]


def test_sessions_are_dropped_unless_kept():
    wf = _three([])
    for i in range(3):
        wf.invoke({"cik": f"{i}"})
    assert wf.session_count() == 0
    with pytest.raises(KeyError):
        _three([], {"a": lambda s: (_ for _ in ()).throw(KeyError("x"))}).invoke({})
    kept = _three([], keep_sessions=True)
    for i in range(3):
        kept.invoke({"cik": f"{i}"})
    assert kept.session_count() == 3  # KB-21 (filings), pinned until Stage 5


def test_shared_between_threads():
    wf = _three([], {"c": lambda s: {**s, "done": s["i"]}})
    out = {}

    def go(i):
        out[i] = wf.invoke({"i": i})

    ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert out == {i: {"i": i, "done": i} for i in range(8)}


def test_a_step_reached_twice_is_rejected():
    with pytest.raises(ValueError, match="step 'a' is reached twice"):
        Workflow(
            "wf",
            [Step("a", dict), Step("b", dict)],
            entry="a",
            routes={"a": "b", "b": "a"},
            state=ReplaceState(),
            app_name="t",
        )
