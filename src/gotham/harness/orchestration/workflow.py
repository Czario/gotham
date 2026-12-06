"""Step workflows on Google ADK (Stage 4, C8).

A ``Workflow`` is a chain of steps: plain ``state -> state`` functions, each
followed by a route that names the next step or ``END``. ``invoke(state)``
runs the chain as an ADK ``SequentialAgent`` of step agents under a
``Runner`` and returns the final state.

- **Order** comes from the routing table, not the step list: every route
  must lead to one next step (or end), so the steps form a chain.
- **State** lives in the workflow run, not in the ADK session (ADK deep-copies
  session state; steps share objects such as services and documents by
  reference). A ``StateRule`` says how a step's return value updates it:
  ``ReplaceState`` (the result becomes the state; a non-dict keeps it) or
  ``DeclaredKeys`` (merge only the declared keys, ``None`` = no update; what
  LangGraph did for the earnings pipeline, KB-4 included).
- **Threads:** steps run on the caller's thread (``harness/adk_runtime.py``).
- Sessions: each ``invoke`` deletes its ADK session when the run ends, success
  or not (KB-21 fixed in FA-3, D-77: the filings runner used to keep them).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Callable, Mapping, Optional, Protocol, Sequence

from google.adk.agents import BaseAgent, SequentialAgent
from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from gotham.harness.adk_runtime import CallerThread, run_on_adk
from gotham.harness.orchestration.deadline import check_budget
from gotham.harness.tracing.usage import current_run_id, run_context

END = "__end__"
START = "__start__"
_ENDS = (END, "END", None)

StepFn = Callable[[dict[str, Any]], Any]


@dataclass(frozen=True)
class Step:
    name: str
    fn: StepFn
    description: str = ""


@dataclass(frozen=True)
class Route:
    """A route decided from the state; ``targets`` are all its possible answers."""

    choose: Callable[[Any], Optional[str]]  # receives the state mapping
    targets: tuple[str, ...]


class StateRule(Protocol):
    def start(self, state: Mapping[str, Any]) -> dict[str, Any]: ...

    def apply(self, current: dict[str, Any], result: Any) -> dict[str, Any]: ...


class ReplaceState:
    """The step's result becomes the state; a non-dict result keeps it."""

    def start(self, state: Mapping[str, Any]) -> dict[str, Any]:
        return dict(state)

    def apply(self, current: dict[str, Any], result: Any) -> dict[str, Any]:
        return dict(result) if isinstance(result, dict) else current


@dataclass(frozen=True)
class DeclaredKeys:
    """Only declared keys exist: input and updates are filtered to them."""

    keys: frozenset[str] | set[str]

    def start(self, state: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in state.items() if k in self.keys}

    def apply(self, current: dict[str, Any], result: Any) -> dict[str, Any]:
        if result is None:
            return current
        if not isinstance(result, dict):
            raise TypeError(f"Expected dict, got {result}")
        return {**current, **{k: v for k, v in result.items() if k in self.keys}}


@dataclass(frozen=True)
class Edge:
    source: str
    target: str


@dataclass(frozen=True)
class GraphView:
    nodes: dict[str, Any]
    edges: list[Edge] = field(default_factory=list)


class Workflow:
    """A chain of steps run on ADK; ``invoke(state) -> state``."""

    def __init__(
        self,
        name: str,
        steps: Sequence[Step],
        *,
        entry: str,
        routes: Mapping[str, str | Route | None],
        state: StateRule,
        app_name: str,
    ) -> None:
        self.name = name
        self.steps = {s.name: s for s in steps}
        self.entry = entry
        self.routes = dict(routes)
        self.state_rule = state
        self.app_name = app_name
        self.session_service = InMemorySessionService()
        self.chain = self._chain()

    def _targets(self, name: str) -> tuple[Optional[str], ...]:
        route = self.routes.get(name)
        if isinstance(route, Route):
            return route.targets
        return (route,)

    def _chain(self) -> list[str]:
        chain: list[str] = []
        current: Optional[str] = self.entry
        while current not in _ENDS:
            assert current is not None
            if current not in self.steps:
                raise ValueError(f"{self.name}: route to unknown step {current!r}")
            if current in chain:
                raise ValueError(f"{self.name}: step {current!r} is reached twice")
            chain.append(current)
            nexts = {t for t in self._targets(current) if t not in _ENDS}
            if len(nexts) > 1:
                raise ValueError(
                    f"{self.name}: step {current!r} must route to one next step "
                    f"(or end), not {sorted(nexts)}"
                )
            current = next(iter(nexts), None)
        return chain

    def session_count(self) -> int:
        return sum(
            len(by_user)
            for by_app in self.session_service.sessions.values()
            for by_user in by_app.values()
        )

    def get_graph(self) -> GraphView:
        nodes: dict[str, Any] = {START: START, END: END, **self.steps}
        edges = [Edge(START, self.entry)]
        for name in self.steps:
            for target in self._targets(name):
                edges.append(Edge(name, END if target in _ENDS else str(target)))
        return GraphView(nodes=nodes, edges=edges)

    def invoke(
        self, state: Mapping[str, Any], config: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Run the steps on *state*; return the final state."""
        run = _WorkflowRun(self, self.state_rule.start(state))
        root = SequentialAgent(
            name=self.name,
            sub_agents=[_StepAgent(name=n, workflow_run=run) for n in self.chain],
        )
        runner = Runner(
            app_name=self.app_name, agent=root, session_service=self.session_service
        )
        user_id = str(state.get("cik") or state.get("ticker") or "system")

        async def drive(caller: CallerThread) -> None:
            run.caller = caller
            session = await self.session_service.create_session(
                app_name=self.app_name, user_id=user_id
            )
            try:
                async for _event in runner.run_async(
                    user_id=user_id,
                    session_id=session.id,
                    new_message=types.Content(
                        role="user", parts=[types.Part(text=self.name)]
                    ),
                ):
                    pass
            finally:
                await self.session_service.delete_session(
                    app_name=self.app_name, user_id=user_id, session_id=session.id
                )

        # OBS-1 (D-80): model calls in this run carry one run id: the enclosing
        # run's, else the state's ``run_id``, else a new one.
        run_id = current_run_id() or str(state.get("run_id") or uuid.uuid4().hex)
        with run_context(run_id):
            run_on_adk(drive)
        return dict(run.state)


class _WorkflowRun:
    """One invocation: the state and which step runs next."""

    def __init__(self, workflow: Workflow, state: dict[str, Any]) -> None:
        self.workflow = workflow
        self.state = state
        self.next: Optional[str] = workflow.entry
        self.caller: CallerThread  # set when the run starts

    def execute(self, name: str) -> None:
        """Run step *name* and its route, on the caller's thread."""
        wf = self.workflow
        check_budget()  # HAR-6: stop between steps once the job is out of time
        result = wf.steps[name].fn(dict(self.state))
        self.state = wf.state_rule.apply(self.state, result)
        route = wf.routes.get(name)
        chosen = route.choose(self.state) if isinstance(route, Route) else route
        if chosen in _ENDS:
            self.next = None
            return
        position = wf.chain.index(name)
        successor = wf.chain[position + 1] if position + 1 < len(wf.chain) else None
        if chosen != successor:
            raise ValueError(
                f"{wf.name}: route from {name!r} chose {chosen!r}, not the next "
                f"step {successor!r}"
            )
        self.next = chosen


class _StepAgent(BaseAgent):
    """One workflow step as an ADK agent; runs only when the route chose it."""

    model_config = {"arbitrary_types_allowed": True}
    workflow_run: Any = None

    async def _run_async_impl(self, ctx: Any) -> AsyncGenerator[Event, None]:
        run: _WorkflowRun = self.workflow_run
        if run.next != self.name:
            return
        await run.caller.call(run.execute, self.name)
        yield Event(author=self.name, invocation_id=ctx.invocation_id)
